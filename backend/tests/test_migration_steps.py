"""Migrating busy tables: `shelf.migration_steps`, and 0031, which uses it.

These run alembic for real, against a database of their own next to the
suite's, since they move its schema back and forth.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shelf import migration_steps
from shelf.config import settings
from tests.conftest import _create_database_if_missing

BEFORE = "0030_issue_reporting"
AFTER = "0031_stop_generating_tsv"
TABLES = ("attachments", "attachment_pages", "notes")
SEARCH = "SELECT count(*) FROM attachment_pages WHERE text ILIKE '%word%'"


def _migrations_url(url: str) -> str:
    """The database of these tests, next to the suite's own at ``url``.

    Refuses to name the suite's own, which these tests would empty and
    downgrade: Postgres cuts names off after 63 bytes.
    """
    parts = urlsplit(url)
    path = f"{parts.path}_migrations"
    if path.encode()[1:64] == parts.path.encode()[1:64]:
        raise RuntimeError(f"{path[1:]!r} would be the suite's own database")
    return urlunsplit(parts._replace(path=path))


def _config() -> Config:
    # No ini file: its logging setup would switch off the suite's loggers.
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).resolve().parents[1] / "alembic")
    )
    return config


async def _alembic(direction: str, revision: str) -> None:
    config = _config()
    # In a thread, because env.py runs an event loop of its own.
    await asyncio.to_thread(getattr(command, direction), config, revision)


@pytest_asyncio.fixture
async def db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    """The database at the revision before 0031, with one page of text."""
    url = _migrations_url(settings.database_url)
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(migration_steps, "LOCK_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(migration_steps, "PAUSE_SECONDS", 0.5)
    monkeypatch.setattr(migration_steps, "TOTAL_SECONDS", 20.0)
    await _create_database_if_missing(url)
    engine = create_async_engine(url)
    await _alembic("upgrade", "head")
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE users CASCADE"))
    await _alembic("downgrade", BEFORE)
    async with engine.begin() as conn:
        ids = {k: uuid.uuid4() for k in ("user", "space", "item", "att")}
        for statement in (
            "INSERT INTO users (id, email, display_name, created_at, updated_at) "
            "VALUES (:user, 'a@example.com', 'A', now(), now())",
            "INSERT INTO spaces (id, slug, name, owner_id, created_at, updated_at) "
            "VALUES (:space, 's', 'S', :user, now(), now())",
            "INSERT INTO items (id, space_id, item_type, data, created_at, updated_at) "
            "VALUES (:item, :space, 'document', '{}', now(), now())",
            "INSERT INTO attachments "
            "(id, item_id, storage_key, filename, content_type, created_at, updated_at) "
            "VALUES (:att, :item, 'k', 'f', 'application/pdf', now(), now())",
            "INSERT INTO attachment_pages (attachment_id, page_number, text) "
            "VALUES (:att, 1, 'one word')",
        ):
            await conn.execute(text(statement), ids)
    yield engine
    await engine.dispose()


@pytest.mark.parametrize("query", ["", "?ssl=disable", "?application_name=ci&ssl=disable"])
def test_these_tests_use_a_database_of_their_own(query: str) -> None:
    suite = f"postgresql+asyncpg://user:p%40ss@db.example:5433/x_test{query}"
    assert _migrations_url(suite) == suite.replace("/x_test", "/x_test_migrations")


def test_a_name_that_postgres_cuts_down_to_the_suites_own_is_refused() -> None:
    with pytest.raises(RuntimeError, match="the suite's own database"):
        _migrations_url(f"postgresql+asyncpg://db.example/{'x' * 58}_test?ssl=disable")


async def _state(db: AsyncEngine) -> tuple[str, list[str], list[str]]:
    """Revision, tables whose tsv is generated, tables with its index."""
    async with db.connect() as conn:
        revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        generated = await conn.scalars(
            text(
                "SELECT table_name FROM information_schema.columns "
                "WHERE column_name = 'tsv' AND is_generated = 'ALWAYS'"
            )
        )
        indexed = await conn.scalars(
            text("SELECT tablename FROM pg_indexes WHERE indexname LIKE 'ix_%_tsv'")
        )
        return (
            str(revision),
            sorted(generated, key=TABLES.index),
            sorted(indexed, key=TABLES.index),
        )


async def _until_waiting(db: AsyncEngine) -> None:
    """Return when the migration waits for a table."""
    async with db.connect() as conn:
        for _ in range(200):
            if await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted "
                    "AND mode = 'AccessExclusiveLock'"
                )
            ):
                return
            await asyncio.sleep(0.05)
    raise AssertionError("the migration never waited")


async def test_a_long_transaction_neither_deadlocks_nor_blocks_the_search(
    db: AsyncEngine,
) -> None:
    """A transaction uses attachments, and attachment_pages later on; the
    search uses attachment_pages. Holding one table while waiting for the
    other would deadlock, or make the search wait for the transaction."""
    waits = []
    async with db.connect() as writer:
        await writer.execute(text("SELECT * FROM attachments"))
        migration = asyncio.create_task(_alembic("upgrade", AFTER))
        await _until_waiting(db)
        for query in (SEARCH, "SELECT count(*) FROM attachments"):
            async with db.connect() as reader:
                started = time.monotonic()
                await reader.execute(text(query))
                waits.append(time.monotonic() - started)
        await writer.execute(text("UPDATE attachment_pages SET text = 'another word'"))
        await writer.commit()
    await migration
    assert waits[0] < 0.5
    # The lock timeout, and room for a slow machine; the writer was still
    # holding the table then.
    assert waits[1] < 2.0
    assert await _state(db) == (AFTER, [], [])


@pytest.mark.parametrize("busy", TABLES)
async def test_giving_up_names_the_table_and_a_second_run_finishes(
    db: AsyncEngine, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    """From one revision further back, so that the revision must move to
    the last migration that was completed."""
    await _alembic("downgrade", "0029_attachment_convert")
    monkeypatch.setattr(migration_steps, "TOTAL_SECONDS", 3.0)
    async with db.connect() as writer:
        await writer.execute(text(f"SELECT * FROM {busy}"))
        started = time.monotonic()
        with pytest.raises(migration_steps.TableBusyError, match=f"'{busy}' was busy.*safe to run"):
            await _alembic("upgrade", AFTER)
        assert time.monotonic() - started < 5
        left = list(TABLES[TABLES.index(busy) :])
        assert await _state(db) == (BEFORE, left, left)
    await _alembic("upgrade", AFTER)
    assert await _state(db) == (AFTER, [], [])


async def test_another_error_is_not_retried(
    db: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.begin() as conn:
        await conn.execute(text("ALTER TABLE notes RENAME COLUMN tsv TO other"))
    try:
        with pytest.raises(DBAPIError, match="tsv"):
            await _alembic("upgrade", AFTER)
        assert (await _state(db))[0] == BEFORE
    finally:
        async with db.begin() as conn:
            await conn.execute(text("ALTER TABLE notes RENAME COLUMN other TO tsv"))
    await _alembic("upgrade", AFTER)


async def test_text_over_the_limit_fits_now_and_stops_the_downgrade(
    db: AsyncEngine,
) -> None:
    long_text = " ".join(f"w{n}" for n in range(250_000))
    store = text("UPDATE attachment_pages SET text = :t")
    with pytest.raises(DBAPIError, match="too long for tsvector"):
        async with db.begin() as conn:
            await conn.execute(store, {"t": long_text})

    await _alembic("upgrade", AFTER)
    async with db.begin() as conn:
        # Values from before stay, unread.
        assert await conn.scalar(text("SELECT tsv FROM attachment_pages")) == "'one':1 'word':2"
        await conn.execute(store, {"t": long_text})

    with pytest.raises(DBAPIError, match="too long for tsvector"):
        await _alembic("downgrade", BEFORE)
    assert await _state(db) == (AFTER, ["attachments"], ["attachments"])
    async with db.begin() as conn:
        assert await conn.scalar(text("SELECT text FROM attachment_pages")) == long_text
        await conn.execute(store, {"t": "one word"})
    await _alembic("downgrade", BEFORE)
    assert await _state(db) == (BEFORE, list(TABLES), list(TABLES))
    async with db.connect() as conn:
        assert await conn.scalar(text("SELECT tsv FROM attachment_pages")) == "'one':1 'word':2"


async def test_the_sql_script_mode_runs_each_step_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config()
    await asyncio.to_thread(command.upgrade, config, f"{BEFORE}:{AFTER}", True)
    script = capsys.readouterr().out
    assert script.count("DROP EXPRESSION IF EXISTS") == 3
    assert script.count("DROP INDEX IF EXISTS") == 3
