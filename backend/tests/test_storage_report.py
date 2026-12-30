"""The report of stored objects no row names.

The store is obstore's MemoryStore. It lists in key order and holds an upload
beside its renderings (``<key>`` and ``<key>/derived/…``) like S3 does, which a
directory on disk can't. Two things differ from S3 and are set by the tests:
objects can't be backdated, so the report is asked for as of a later time, and
ETags are counters, so the tests that are about ETags put S3's in the listing.
"""

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone

import httpx
import obstore
import pytest
from httpx import AsyncClient
from obstore.exceptions import GenericError
from obstore.store import MemoryStore
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shelf.config import settings
from shelf.db import session_factory
from shelf.models import (
    Attachment,
    AttachmentDerivation,
    AttachmentProcessing,
    AuditEvent,
    Item,
    Space,
    User,
)
from shelf.scripts import storage_report as command
from shelf.services import storage, storage_report
from shelf.services.storage import StoredObject
from shelf.services.storage_report import Group, NoReportError, Report

from .helpers import serve_objects

DAY = timedelta(days=1)
MD5 = '"0123456789abcdef0123456789abcdef"'
OTHER_MD5 = '"fedcba9876543210fedcba9876543210"'


@pytest.fixture(autouse=True)
def store() -> Iterator[MemoryStore]:
    memory = MemoryStore()
    storage._store = memory
    yield memory
    storage.reset_store()


@pytest.fixture
async def item(client: AsyncClient) -> Item:
    """An item in a space, in a database that is otherwise empty."""
    async with session_factory() as db:
        user = User(email="a@example.com", display_name="A")
        db.add(user)
        await db.flush()
        space = Space(slug="s", name="S", owner_id=user.id)
        db.add(space)
        await db.flush()
        row = Item(space_id=space.id, item_type="document", data={})
        db.add(row)
        await db.commit()
        return row


async def put(key: str, body: bytes = b"%PDF") -> str:
    await obstore.put_async(storage.get_store(), key, body)
    return key


async def add_row(item: Item, key: str | None = None) -> Attachment:
    id_ = uuid.uuid4()
    att = Attachment(
        id=id_,
        item_id=item.id,
        storage_key=key or storage.attachment_storage_key(item.space_id, item.id, id_),
        filename="a.pdf",
        content_type="application/pdf",
    )
    async with session_factory() as db:
        db.add(att)
        await db.commit()
    return att


def new_key(item: Item) -> str:
    return storage.attachment_storage_key(item.space_id, item.id, uuid.uuid4())


async def report(*, later: timedelta = 2 * DAY, verify: bool = False) -> Report:
    return await storage_report.build_report(now=datetime.now(UTC) + later, verify=verify)


def counts(groups: dict[str, Group]) -> dict[str, int]:
    return {name: g.objects for name, g in groups.items()}


def change_listing(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[StoredObject], StoredObject]
) -> None:
    real = storage.list_objects

    async def changed(directory: str) -> AsyncIterator[list[StoredObject]]:
        async for page in real(directory):
            yield [change(o) for o in page]

    monkeypatch.setattr(storage, "list_objects", changed)


# ── What counts as in use ────────────────────────────────────────────────────


async def test_objects_are_sorted_by_what_the_database_knows(item: Item) -> None:
    att = await add_row(item)
    live = await put(att.storage_key)
    # The copy is in use although no row says it was made.
    await put(storage.original_key(live))
    rendering = await put(storage.derived_key(live, "ocr"))
    parent = await put(f"{storage.derived_prefix(live)}parent.pdf")
    async with session_factory() as db:
        assert await db.get(AttachmentProcessing, att.id) is None
        db.add(
            AttachmentDerivation(
                attachment_id=att.id,
                kind="ocr",
                storage_key=rendering,
                parent_storage_key=parent,
                engine="t",
            )
        )
        await db.commit()

    gone = new_key(item)
    unused = [gone, storage.original_key(gone), storage.derived_key(gone, "ocr")]
    unused.append(storage.derived_key(live, "outline"))
    for key in unused:
        await put(key)

    other = [uuid.uuid4() for _ in range(3)]
    foreign = [
        storage.attachment_storage_key(*other),
        f"items/{other[1]}/attachments/{other[2]}",
        "spaces/notes.txt",
        f"{gone}.bak",
    ]
    for key in [*foreign, "elsewhere/x", "top.txt"]:
        await put(key)

    r = await report()

    assert r.in_use.objects == 4
    assert counts(r.unused) == {
        "upload, attachment gone": 1,
        "second copy, attachment gone": 1,
        "rendering, attachment gone": 1,
        "rendering, attachment exists": 1,
    }
    assert sorted(k for g in r.unused.values() for k in g.keys) == sorted(unused)
    assert counts(r.maybe_foreign) == {
        "in a space this database doesn't have": 1,
        "old layout, attachment unknown": 1,
        "not a name Shelf gives": 2,
    }
    assert r.not_listed == ["elsewhere/", "top.txt"]
    assert r.listed.objects == 4 + len(unused) + len(foreign)


async def test_only_an_upload_has_a_second_copy(item: Item) -> None:
    att = await add_row(item)
    live = await put(att.storage_key)
    rendering = await put(storage.derived_key(live, "ocr"))
    beside_rendering = await put(storage.original_key(rendering))
    # Named by its own row, whatever it ends in.
    named = await put(storage.original_key(storage.derived_key(live, "outline")))
    async with session_factory() as db:
        for key in (rendering, named):
            db.add(
                AttachmentDerivation(
                    attachment_id=att.id,
                    kind="ocr",
                    storage_key=key,
                    parent_storage_key=live,
                    engine="t",
                )
            )
        await db.commit()
    r = await report()
    assert r.in_use.objects == 3
    assert counts(r.unused) == {"rendering, attachment exists": 1}
    assert r.unused["rendering, attachment exists"].keys == [beside_rendering]
    assert r.second_copies == {}


@pytest.mark.parametrize("name", storage_report.DIRECTORIES)
async def test_an_object_named_like_a_directory_is_shown_as_not_looked_at(
    item: Item, name: str
) -> None:
    await put((await add_row(item)).storage_key)
    await put(name)
    r = await report()
    assert (r.listed.objects, r.not_listed) == (1, [name])


async def test_an_old_layout_key_is_known_from_the_audit_log(item: Item) -> None:
    await add_row(item)
    attachment = uuid.uuid4()
    await put(f"items/{uuid.uuid4()}/attachments/{attachment}")
    async with session_factory() as db:
        db.add(
            AuditEvent(action="attachment.delete", target_type="attachment", target_id=attachment)
        )
        await db.commit()
    r = await report()
    assert counts(r.unused) == {"upload, attachment gone": 1}
    assert not r.maybe_foreign


async def test_a_file_under_another_key_than_its_row_names_stands_apart(item: Item) -> None:
    att = await add_row(item)
    stored = await put(f"items/{item.id}/attachments/{att.id}")
    await put(storage.original_key(stored))
    r = await report()
    assert counts(r.misplaced) == {"upload": 1, "second copy": 1}
    assert not r.unused
    shown = storage_report.as_text(r, keys=True)
    assert "may be the only copy of a file" in shown
    assert stored in shown


async def test_a_row_committed_while_listing_is_found(
    item: Item, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_row(item)
    key = await put(new_key(item))
    real = storage.list_objects

    async def commit_after_listing(directory: str) -> AsyncIterator[list[StoredObject]]:
        async for page in real(directory):
            await add_row(item, key)
            yield page

    monkeypatch.setattr(storage, "list_objects", commit_after_listing)
    r = await report()
    assert (r.in_use.objects, r.unused) == (1, {})


def test_every_key_storage_gives_is_recognised_and_listed() -> None:
    """Fails when the layout in storage.py changes without the report."""
    space, item_id, attachment = (uuid.uuid4() for _ in range(3))
    upload = storage.attachment_storage_key(space, item_id, attachment)
    for key, kind in (
        (upload, "upload"),
        (storage.original_key(upload), "second copy"),
        (storage.derived_key(upload, "ocr"), "rendering"),
    ):
        assert storage_report.parse_key(key) == storage_report.KeyParts(
            upload, space, item_id, attachment, kind
        )
        assert key.split("/")[0] in storage_report.DIRECTORIES


# ── What is too recent to judge ──────────────────────────────────────────────


async def test_recent_objects_are_left_out(item: Item) -> None:
    live = await put((await add_row(item)).storage_key)
    await put(storage.original_key(live))
    await put(new_key(item))
    r = await report(later=timedelta(hours=23))
    assert (r.too_recent.objects, r.unused) == (1, {})
    assert counts(r.second_copies) == {storage_report.RECENT_COPY: 1}
    r = await report(later=timedelta(hours=25))
    assert (r.too_recent.objects, counts(r.unused)) == (0, {"upload, attachment gone": 1})
    with pytest.raises(NoReportError, match="at least 1 hour"):
        await storage_report.build_report(min_age=timedelta(minutes=59))


async def test_objects_stored_during_an_open_transaction_are_left_out(item: Item) -> None:
    await add_row(item)
    async with session_factory() as copying:
        await copying.execute(text("SELECT 1"))
        await put(new_key(item))
        r = await report()
        assert (r.too_recent.objects, r.unused) == (1, {})
        assert "transaction is open since" in storage_report.as_text(r)
    r = await report()
    assert (r.too_recent.objects, counts(r.unused)) == (0, {"upload, attachment gone": 1})


async def test_no_report_when_other_sessions_are_hidden(
    item: Item, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_row(item)
    engine = create_async_engine(settings.database_url)
    async with engine.connect() as conn, session_factory() as other:
        await other.execute(text("SELECT 1"))
        # Rolled back at the end, so the role never exists outside this test.
        await conn.execute(text("CREATE ROLE storage_report_test"))
        await conn.execute(
            text("GRANT SELECT ON ALL TABLES IN SCHEMA public TO storage_report_test")
        )
        await conn.execute(text("SET LOCAL ROLE storage_report_test"))
        # On the connection that has the role.
        monkeypatch.setattr(
            storage_report,
            "session_factory",
            async_sessionmaker(conn, join_transaction_mode="create_savepoint"),
        )
        with pytest.raises(NoReportError, match="transactions of other roles"):
            await report()
        await conn.rollback()
    await engine.dispose()


# ── Second copies ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("size", "etag", "verdict"),
    [
        (4, MD5, storage_report.IDENTICAL_ETAG),
        (4, OTHER_MD5, storage_report.NOT_PROVED),
        (4, f'{MD5[:-1]}-3"', storage_report.NOT_PROVED),
        (4, None, storage_report.NOT_PROVED),
        (5, MD5, storage_report.DIFFERENT),
    ],
)
def test_what_size_and_etag_prove(size: int, etag: str | None, verdict: str) -> None:
    at = datetime(2026, 1, 1, tzinfo=UTC)
    assert (
        storage_report.compare_copy(
            StoredObject("k.original", 4, at, MD5), StoredObject("k", size, at, etag)
        )
        == verdict
    )


def test_equal_etags_that_are_no_md5_prove_nothing() -> None:
    o = StoredObject("k", 4, datetime(2026, 1, 1, tzinfo=UTC), '"7"')
    assert storage_report.compare_copy(o, o) == storage_report.NOT_PROVED


async def test_verify_reads_both_only_where_the_etag_proves_nothing(
    item: Item, monkeypatch: pytest.MonkeyPatch
) -> None:
    bodies: dict[str, bytes] = {}
    in_parts: set[str] = set()
    for live, copy, parts in (
        (b"same", b"same", False),
        (b"in parts", b"in parts", True),
        (b"new text", b"old text", True),
    ):
        key = (await add_row(item)).storage_key
        bodies |= {key: live, storage.original_key(key): copy}
        if parts:
            in_parts.add(key)
    for key, body in bodies.items():
        await put(key, body)

    def s3_etag(o: StoredObject) -> StoredObject:
        md5 = hashlib.md5(bodies[o.key]).hexdigest()
        etag = f'"{md5}-2"' if o.key in in_parts else f'"{md5}"'
        return StoredObject(o.key, o.size, o.modified, etag)

    change_listing(monkeypatch, s3_etag)
    read: list[str] = []

    async def body_of(key: str) -> bytes:
        read.append(key)
        return bodies[key]

    serve_objects(monkeypatch, body_of)

    r = await report()
    assert counts(r.second_copies) == {
        storage_report.IDENTICAL_ETAG: 1,
        storage_report.NOT_PROVED: 2,
    }
    assert (read, r.downloaded_bytes) == ([], 0)

    r = await report(verify=True)
    assert counts(r.second_copies) == {
        storage_report.IDENTICAL_ETAG: 1,
        storage_report.IDENTICAL_SHA256: 1,
        storage_report.DIFFERENT: 1,
    }
    assert len(read) == 4
    assert r.downloaded_bytes == 4 * 8


async def test_a_missing_upload_is_told_from_an_unreachable_store(
    item: Item, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put(storage.original_key((await add_row(item)).storage_key))
    r = await report()
    assert counts(r.second_copies) == {storage_report.UPLOAD_MISSING: 1}

    async def down(key: str) -> dict[str, object]:
        raise GenericError("connection refused")

    monkeypatch.setattr(storage, "head_object", down)
    with pytest.raises(NoReportError, match="store can't be read"):
        await report()


async def test_a_url_that_cannot_be_signed_ends_the_command(
    item: Item, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    live = await put((await add_row(item)).storage_key)
    await put(storage.original_key(live))
    change_listing(monkeypatch, lambda o: StoredObject(o.key, o.size, o.modified - 2 * DAY, o.etag))
    # MemoryStore signs nothing: a RuntimeError.
    assert "the store can't be read" in await fails(capsys, "--verify")

    async def refuse(*_: object) -> str:
        raise GenericError("no credentials")

    monkeypatch.setattr(storage, "presign_download_internal", refuse)
    assert "no credentials" in await fails(capsys, "--verify")


async def test_reading_a_file_tells_missing_and_cancelled_from_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def signed(key: str) -> str:
        return f"http://store/{key}"

    monkeypatch.setattr(storage, "presign_download_internal", signed)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cancelled":
            raise asyncio.CancelledError
        return httpx.Response({"/missing": 404, "/denied": 403}[request.url.path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as http:
        assert await storage.object_sha256("missing", http) is None
        with pytest.raises(storage.StorageUnavailableError):
            await storage.object_sha256("denied", http)
        with pytest.raises(asyncio.CancelledError):
            await storage.object_sha256("cancelled", http)


# ── Nothing is written ───────────────────────────────────────────────────────


async def test_nothing_is_written(
    item: Item, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = await put((await add_row(item)).storage_key)
    await put(storage.original_key(live))
    await put(new_key(item))

    async def body_of(key: str) -> bytes:
        return b"%PDF"

    serve_objects(monkeypatch, body_of)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("the report wrote to the store")

    for name in ("put", "copy", "delete", "rename"):
        for function in (name, f"{name}_async"):
            monkeypatch.setattr(obstore, function, refuse)
            monkeypatch.setattr(storage, function, refuse, raising=False)
    before = await obstore.list(store).collect_async()
    r = await report(verify=True)
    assert r.listed.objects == 3
    assert await obstore.list(store).collect_async() == before

    with pytest.raises(NoReportError, match="read-only transaction"):
        async with storage_report.read_only_session() as db:
            await db.execute(update(Attachment).values(filename="b.pdf"))


# ── The output ───────────────────────────────────────────────────────────────


def test_times_are_shown_in_utc() -> None:
    zone = timezone(timedelta(hours=5))
    at = datetime(2026, 3, 2, 1, 30, tzinfo=zone)
    r = Report(judged_before=at, open_transaction_since=at)
    r.listed.add(StoredObject("k", 1, at, None))
    shown = storage_report.as_text(r)
    assert shown.count("2026-03-01 20:30 UTC") == 2
    assert "2026-03-01 to 2026-03-01" in shown
    assert "2026-03-02" not in shown


# ── The command ──────────────────────────────────────────────────────────────


async def fails(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    """Run the command, which must fail with one line and no report."""
    assert await command.run(argv) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("\n") == 1
    assert err.startswith("No report: ")
    return err


async def test_the_command_prints_a_report(item: Item, capsys: pytest.CaptureFixture[str]) -> None:
    await add_row(item)
    key = await put(new_key(item))
    assert await command.run([]) == 0
    shown = capsys.readouterr().out
    assert "too recent to judge" in shown
    for unseen in ("multipart", "old versions", "clone", "older dump"):
        assert unseen in shown

    r = await report()
    assert key not in storage_report.as_text(r)
    assert key in storage_report.as_text(r, keys=True)
    group = "upload, attachment gone"
    assert "keys" not in json.loads(storage_report.as_json(r))["unused"][group]
    assert json.loads(storage_report.as_json(r, keys=True))["unused"][group]["keys"] == [key]


async def test_no_report_without_attachments(
    item: Item, capsys: pytest.CaptureFixture[str]
) -> None:
    await put(new_key(item))
    assert "no attachment" in await fails(capsys)


async def test_no_report_when_the_listing_breaks_off(
    item: Item, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_row(item)
    await put(new_key(item))
    real = obstore.list

    def breaks_off(*args: object, **kwargs: object) -> AsyncIterator[object]:
        async def pages() -> AsyncIterator[object]:
            async for page in real(*args, **kwargs):  # type: ignore[call-overload]
                yield page
                raise GenericError("connection reset\n\nDebug source: ...")

        return pages()

    monkeypatch.setattr(obstore, "list", breaks_off)
    assert "connection reset" in await fails(capsys, "--json")


async def test_no_report_when_the_store_or_the_database_is_away(
    item: Item, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_row(item)

    async def down(*_: object, **__: object) -> None:
        raise GenericError("connection refused")

    with monkeypatch.context() as m:
        m.setattr(storage, "list_with_delimiter_async", down)
        assert "the store can't be read" in await fails(capsys)

    nowhere = create_async_engine("postgresql+asyncpg://shelf@127.0.0.1:1/shelf")
    monkeypatch.setattr(storage_report, "session_factory", async_sessionmaker(nowhere))
    assert "the database can't be read" in await fails(capsys)
    await nowhere.dispose()
