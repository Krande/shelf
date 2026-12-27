#!/usr/bin/env python
"""Check that the last release still works on this branch's schema.

An upgrade migrates the database first and replaces the pods afterwards, so
for a while (or for long, if the rollout stalls) the previous release runs
on the new schema. This check does the same: it migrates an empty database
with this branch's migrations, takes the source of the last release tag out
of git, and has *that* code's models insert, read back, change and delete
two rows in every table they know: one with every column filled, one with
only what is required. The tables and values come from the old models, so
there is no list to keep up to date.

    pixi run check-old-code            # against the last release tag
    pixi run check-old-code --old REF  # against any commit

Needs the Postgres that SHELF_DATABASE_URL names, in the environment or else
in backend/.env, wherever this is started; it works in a database of its own
there, `<name>_oldcode`, which it recreates.

A table may be exempted in backend/alembic/old_code_exceptions.toml, for one
release and with a reason.

What it does not catch: SQL that the old code writes by hand rather than
through the models; a column that keeps its name and type but changes its
meaning; a new limit or constraint that only some values run into; locks and
the time a migration takes; the state between two steps of a migration;
tables that need a row in an exempted one, which it lists as not tried; and
rows from before the migration, since the database starts empty.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
EXCEPTIONS = BACKEND / "alembic" / "old_code_exceptions.toml"


# ── This branch's side ───────────────────────────────────────────────────────


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True)


def last_release() -> str | None:
    """The newest release tag HEAD builds on; None when there is none."""
    found = _git("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*")
    if found.returncode == 0:
        return found.stdout.decode().strip()
    if _git("rev-parse", "--is-shallow-repository").stdout.strip() == b"true":
        sys.exit("No release tag in this shallow clone. Fetch the history and the tags first.")
    return None


def exceptions_for(release: str, path: Path = EXCEPTIONS) -> dict[str, str]:
    """Table -> reason, for one release. Exits when a reason is missing."""
    accepted = {}
    for entry in tomllib.loads(path.read_text()).get("exception", []):
        if not str(entry.get("reason", "")).strip():
            sys.exit(f"{path.name}: the exception for {entry.get('table')!r} gives no reason.")
        if entry["release"] == release:
            accepted[entry["table"]] = entry["reason"].strip()
    return accepted


def configured_url() -> str:
    """The backend's database URL. The settings look for .env in the current
    directory by default, which need not be backend/."""
    from shelf.config import Settings

    return Settings(_env_file=BACKEND / ".env").database_url  # type: ignore[call-arg]


def with_database(url: str, name: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))


def own_database(url: str) -> str:
    """The URL of the database this check recreates, next to the one at
    ``url``. Never that one itself: Postgres cuts names off after 63 bytes."""
    name = urlsplit(url).path.lstrip("/")
    own = f"{name}_oldcode"
    if own.encode()[:63] == name.encode()[:63]:
        sys.exit(f"The database name {name!r} is too long to add '_oldcode' to it.")
    return with_database(url, own)


async def _recreate_database(url: str) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    name = urlsplit(url).path.lstrip("/")
    admin = create_async_engine(with_database(url, "postgres"), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--old", metavar="REF", help="compare with this commit instead")
    parser.add_argument("--exercise", metavar="RELEASE", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.exercise:
        return asyncio.run(_exercise(args.exercise))

    old = args.old or last_release()
    if old is None:
        print("No release tag yet, so there is no older version to check. Passed.")
        return 0
    archive = _git("archive", old, "backend/src")
    if archive.returncode != 0:
        sys.exit(f"Can't read the source of {old}: {archive.stderr.decode().strip()}")

    url = own_database(configured_url())
    asyncio.run(_recreate_database(url))
    env = {**os.environ, "SHELF_DATABASE_URL": url}
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
    )
    if migrated.returncode != 0:
        sys.exit(f"This branch's migrations failed:\n{migrated.stdout}\n{migrated.stderr}")

    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(tmp, filter="data")
        source = Path(tmp) / "backend" / "src"
        return subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--exercise", old],
            cwd=tmp,
            env={**env, "PYTHONPATH": str(source), "OLD_SOURCE": str(source)},
        ).returncode


# ── The old release's side: `shelf` is its source from here on ───────────────

_serial = 0


def _value(column: Any, choices: dict[str, list[str]]) -> Any:
    """A new value for a column, different from the ones before it."""
    global _serial
    _serial += 1
    n = _serial
    if column.name in choices:
        return choices[column.name][n % len(choices[column.name])]
    make: dict[type, Callable[[], Any]] = {
        str: lambda: f"value {n}",
        bool: lambda: n % 2 == 0,
        int: lambda: n,
        float: lambda: n + 0.5,
        dict: lambda: {"value": n},
        uuid.UUID: uuid.uuid4,
        datetime: lambda: datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=n),
        date: lambda: date(2020, 1, 1) + timedelta(days=n),
    }
    kind = column.type.python_type
    if kind not in make:
        raise TypeError(f"no test value for a {kind.__name__}; add one to {Path(__file__).name}")
    return make[kind]()


def _choices(table: Any) -> dict[str, list[str]]:
    """The values that a CHECK (column IN (...)) in the models allows."""
    from sqlalchemy import CheckConstraint

    found = {}
    for constraint in table.constraints:
        if isinstance(constraint, CheckConstraint):
            match = re.fullmatch(r"\s*(\w+) IN \((.*)\)\s*", str(constraint.sqltext))
            if match:
                found[match[1]] = re.findall(r"'([^']*)'", match[2])
    return found


def _new_row(mapper: Any, index: int, made: dict[str, list[Any]]) -> dict[str, Any]:
    """Attribute values for the first (every column) or second (required
    columns only) row of a table."""
    table = mapper.local_table
    values: dict[str, Any] = {}
    foreign = 0
    for column in table.columns:
        if column.computed is not None:
            continue
        has_default = column.default is not None or column.server_default is not None
        if index == 1 and (column.nullable or has_default):
            continue
        key = mapper.get_property_by_column(column).key
        if column.foreign_keys:
            target = next(iter(column.foreign_keys)).column
            if target.table is table:
                continue  # a parent in the same table; none exists yet
            # Two references to one table get different rows.
            row = made[target.table.name][(index + foreign) % 2]
            values[key] = row[target.name]
            foreign += 1
        else:
            values[key] = _value(column, _choices(table))
    return values


async def _exercise(release: str) -> int:
    import shelf
    from shelf.models import Base

    if not Path(shelf.__file__).is_relative_to(os.environ["OLD_SOURCE"]):
        sys.exit(f"Loaded shelf from {shelf.__file__}, not from the source of {release}.")
    from shelf.db import session_factory

    mappers = {m.local_table.name: m for m in Base.registry.mappers}
    order = [t.name for t in Base.metadata.sorted_tables]
    if unmapped := [t for t in order if t not in mappers]:
        sys.exit(f"Tables without a model class, which this check can't use: {unmapped}")

    failed: dict[str, str] = {}
    skipped: dict[str, str] = {}
    # Table -> its two rows, as column name -> value. Only complete ones.
    made: dict[str, list[dict[str, Any]]] = {}

    async def attempt(table: str, step: str, work: Callable[[Any], None]) -> bool:
        try:
            async with session_factory() as db:
                await db.run_sync(work)
                await db.commit()
        except Exception as exc:
            reason = str(getattr(exc, "orig", None) or exc).split("\n")[0]
            failed[table] = f"{step}: {reason}"
            return False
        return True

    def key_of(mapper: Any, row: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(row[c.name] for c in mapper.primary_key)

    def compare(mapper: Any, obj: Any, expected: dict[str, Any]) -> None:
        for name, value in expected.items():
            if (got := getattr(obj, name)) != value:
                raise ValueError(f"column {name} holds {got!r} after writing {value!r}")

    for table in order:
        mapper = mappers[table]
        needs = {fk.column.table.name for fk in mapper.local_table.foreign_keys} - {table}
        if missing := sorted(needs - made.keys()):
            skipped[table] = f"needs rows in {', '.join(missing)}"
            continue
        rows: list[dict[str, Any]] = []
        written: list[dict[str, Any]] = []

        def insert(db: Any, mapper: Any = mapper, rows: Any = rows, written: Any = written) -> None:
            for index in (0, 1):
                values = _new_row(mapper, index, made)
                obj = mapper.class_(**values)
                db.add(obj)
                db.flush()
                written.append(values)
                rows.append(
                    {
                        c.name: getattr(obj, mapper.get_property_by_column(c).key)
                        for c in mapper.local_table.columns
                        if c.primary_key or c.name in values
                    }
                )

        def read(db: Any, mapper: Any = mapper, rows: Any = rows, written: Any = written) -> None:
            for row, values in zip(rows, written, strict=True):
                obj = db.get(mapper.class_, key_of(mapper, row))
                if obj is None:
                    raise ValueError("the row is not there")
                compare(mapper, obj, values)

        def change(db: Any, mapper: Any = mapper, rows: Any = rows, written: Any = written) -> None:
            for row, values in zip(rows, written, strict=True):
                obj = db.get(mapper.class_, key_of(mapper, row))
                for column in mapper.local_table.columns:
                    if column.primary_key or column.foreign_keys or column.computed is not None:
                        continue
                    name = mapper.get_property_by_column(column).key
                    values[name] = _value(column, _choices(mapper.local_table))
                    setattr(obj, name, values[name])

        if (
            await attempt(table, "insert", insert)
            and await attempt(table, "read", read)
            and await attempt(table, "change", change)
            and await attempt(table, "read after the change", read)
        ):
            made[table] = rows

    for table in reversed(order):
        if table in made:

            def remove(db: Any, table: str = table) -> None:
                for row in made[table]:
                    db.delete(db.get(mappers[table].class_, key_of(mappers[table], row)))
                    db.flush()

            await attempt(table, "delete", remove)

    accepted = exceptions_for(release)
    for table in sorted(failed.keys() & accepted.keys()):
        print(f"  accepted   {table}: {failed.pop(table)}\n             reason: {accepted[table]}")
    for table, why in skipped.items():
        print(f"  not tried  {table}: {why}")
    for table, why in failed.items():
        print(f"  FAILED     {table}: {why}")
    if failed:
        print(
            f"\nThe code of {release} can't work on this branch's schema. It keeps running\n"
            "while the migration does and until its pods are replaced. Make the change in\n"
            "two releases: stop using it now, remove it in a later one. See \"Migrations\"\n"
            "in DEVELOPERS.md, also for a deliberate exception."
        )
        return 1
    print(f"The code of {release} works on this branch's schema: {len(made)} tables checked.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
