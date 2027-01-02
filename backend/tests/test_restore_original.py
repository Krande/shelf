"""Restoring an upload: what the reader serves, what is deleted, and that
no job brings a removed copy back.

The workers run for real on small generated PDFs. Only the OCR engines are
faked (they return a generated PDF with text), and published jobs are
collected and run by the test.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import fitz
import httpx
import obstore
import pytest
from httpx import ASGITransport, AsyncClient
from obstore.exceptions import GenericError
from obstore.store import MemoryStore
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shelf.auth.tokens import mint
from shelf.config import settings
from shelf.db import session_factory
from shelf.main import app
from shelf.models import (
    ApiToken,
    Attachment,
    AttachmentDerivation,
    AttachmentPage,
    AttachmentProcessing,
    AuditEvent,
    User,
)
from shelf.models.base import utcnow
from shelf.services import queue, storage
from shelf.worker import _db_client, extract, ocr, olmocr, outline

from .helpers import get_me, login, store_upload

ADMIN = "admin@example.com"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
# From this many pages on, a PDF without bookmarks is sent to the outline.
PAGES = 30


def _pdf(word: str = "") -> bytes:
    """A PDF of PAGES pages: a heading and text on each, or blank ones."""
    doc = fitz.open()
    for n in range(1, PAGES + 1):
        page = doc.new_page(width=300, height=400)
        if word:
            page.insert_text((20, 40), f"{n}. Heading {word}", fontsize=20)
            for line in range(6):
                text = f"{word} body text of the page"
                page.insert_text((20, 80 + 20 * line), text, fontsize=9)
    out: bytes = doc.tobytes()
    doc.close()
    return out


SCAN = _pdf()
RECOGNISED = _pdf("recognised")
RENDERED = _pdf("rendered")

Job = tuple[str, uuid.UUID]


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStore]:
    store = MemoryStore()
    storage._store = store

    async def fake_presign(key: str, *_: object, **__: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    monkeypatch.setattr(storage, "presign_download", fake_presign)
    yield store
    storage.reset_store()


@pytest.fixture(autouse=True)
def jobs(monkeypatch: pytest.MonkeyPatch) -> list[Job]:
    sent: list[Job] = []

    def capture(kind: str) -> Callable[[uuid.UUID], Awaitable[bool]]:
        async def fake(aid: uuid.UUID) -> bool:
            sent.append((kind, aid))
            return True

        return fake

    for kind in ("extract", "ocr", "ocr_gpu", "outline"):
        monkeypatch.setattr(queue, f"publish_{kind}", capture(kind))
    return sent


@pytest.fixture(autouse=True)
def engines(monkeypatch: pytest.MonkeyPatch) -> None:
    async def recognise(_aid: uuid.UUID, _source: Path, target: Path) -> bool:
        target.write_bytes(RECOGNISED)  # noqa: ASYNC240
        return True

    monkeypatch.setattr(ocr, "_run_ocrmypdf_async", recognise)
    monkeypatch.setattr(olmocr, "_run_olmocr_async", recognise)


@pytest.fixture
async def admin(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> AsyncClient:
    monkeypatch.setattr(settings, "admin_emails", [ADMIN])
    await login(client, ADMIN)
    return client


RUN: dict[str, Callable[[uuid.UUID], Awaitable[None]]] = {
    "extract": extract.extract_attachment,
    "ocr": ocr.ocr_attachment,
    "ocr_gpu": olmocr.olmocr_attachment,
    "outline": outline.outline_attachment,
}


async def _run(jobs: list[Job]) -> list[str]:
    """Run the published jobs and those they publish; returns their kinds."""
    ran = []
    while jobs:
        kind, aid = jobs.pop(0)
        ran.append(kind)
        assert len(ran) < 20, ran
        await RUN[kind](aid)
    return ran


async def _upload(
    client: AsyncClient,
    body: bytes = SCAN,
    filename: str = "a.pdf",
    content_type: str = "application/pdf",
) -> uuid.UUID:
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": "T"}},
    )
    r = await client.post(
        f"/api/items/{r.json()['id']}/attachments",
        json={"filename": filename, "content_type": content_type},
    )
    aid = r.json()["attachment"]["id"]
    await store_upload(aid, body)
    assert (await client.post(f"/api/attachments/{aid}/complete")).status_code == 200
    return uuid.UUID(aid)


async def _put(key: str, body: bytes) -> None:
    await obstore.put_async(storage.get_store(), key, body)


async def _get(key: str) -> bytes:
    res = await obstore.get_async(storage.get_store(), key)
    return bytes(await res.bytes_async())


async def _keys() -> set[str]:
    listed = await obstore.list(storage.get_store()).collect_async()
    return {meta["path"] for meta in listed}


async def _key(aid: uuid.UUID) -> str:
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        return att.storage_key


async def _add_copy(aid: uuid.UUID, kind: str, body: bytes) -> str:
    """A finished run's copy; returns its key."""
    live = await _key(aid)
    key = storage.derived_key(live, kind)
    await _put(key, body)
    async with session_factory() as db:
        db.add(
            AttachmentDerivation(
                attachment_id=aid,
                kind=kind,
                storage_key=key,
                parent_storage_key=live,
                engine="test",
            )
        )
        await db.commit()
    return key


async def _keep_original(aid: uuid.UUID, original: bytes, live: bytes) -> None:
    """The state an in-place rewrite by an older version left."""
    key = await _key(aid)
    await _put(storage.original_key(key), original)
    await _put(key, live)
    async with session_factory() as db:
        row = await db.get(AttachmentProcessing, aid)
        if row is None:
            row = AttachmentProcessing(attachment_id=aid)
            db.add(row)
        row.original_preserved_at = utcnow()
        await db.commit()


async def _kinds(aid: uuid.UUID) -> list[str]:
    async with session_factory() as db:
        rows = await db.scalars(
            select(AttachmentDerivation.kind)
            .where(AttachmentDerivation.attachment_id == aid)
            .order_by(AttachmentDerivation.kind)
        )
        return list(rows)


async def _row(aid: uuid.UUID) -> AttachmentProcessing:
    async with session_factory() as db:
        row = await db.get(AttachmentProcessing, aid)
        assert row is not None
        return row


async def _statuses(aid: uuid.UUID) -> tuple[str, str]:
    row = await _row(aid)
    return row.ocr_status, row.outline_status


async def _served(client: AsyncClient, aid: uuid.UUID) -> bytes:
    """What the reader opens without a chosen version."""
    r = await client.get(f"/api/attachments/{aid}/download")
    assert r.status_code == 200, r.text
    return await _get(r.json()["url"].removeprefix("https://memory/"))


async def _restore(client: AsyncClient, aid: uuid.UUID) -> httpx.Response:
    return await client.post(f"/api/attachments/{aid}/processing/restore_original")


async def _can_restore(client: AsyncClient, aid: uuid.UUID) -> bool:
    r = await client.get(f"/api/attachments/{aid}/processing")
    assert r.status_code == 200, r.text
    return bool(r.json()["can_restore_original"])


async def _processed(client: AsyncClient, jobs: list[Job]) -> uuid.UUID:
    """A scan that went through extraction, OCR and the outline."""
    aid = await _upload(client)
    ran = await _run(jobs)
    assert {"extract", "ocr", "outline"} <= set(ran)
    assert {"ocr", "outline"} <= set(await _kinds(aid))
    return aid


# ── What is shown and what is deleted ────────────────────────────────────


async def test_the_reader_serves_the_upload_again(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _processed(admin, jobs)
    # A second run of each: every copy goes, not only the newest.
    for action in ("ocr", "outline"):
        r = await admin.post(f"/api/attachments/{aid}/processing/{action}")
        assert r.status_code == 200
        await _run(jobs)
    kinds = await _kinds(aid)
    assert kinds.count("ocr") == 2
    assert kinds.count("outline") >= 2
    assert await _served(admin, aid) != SCAN
    assert await _can_restore(admin, aid)
    r = await admin.get(f"/api/attachments/{aid}/derivations")
    removed = r.json()["current_version"]

    r = await _restore(admin, aid)
    assert r.status_code == 200, r.text
    assert r.json() == {"attachment_id": str(aid), "restored": True}

    assert await _served(admin, aid) == SCAN
    assert await _kinds(aid) == []
    assert await _keys() == {await _key(aid)}
    r = await admin.get(f"/api/attachments/{aid}/derivations")
    assert r.json() == {"derivations": [], "current_version": "original"}
    r = await admin.get(
        f"/api/attachments/{aid}/download", params={"version": removed}
    )
    assert r.status_code == 404
    assert not await _can_restore(admin, aid)

    row = await _row(aid)
    assert row.ocr_engine is row.ocr_completed_at is None
    assert row.outline_engine is row.outline_completed_at is None
    async with session_factory() as db:
        # NULL, not a JSON null.
        assert await db.scalar(
            select(AttachmentProcessing.outline_json.is_(None)).where(
                AttachmentProcessing.attachment_id == aid
            )
        )


async def test_a_converted_upload_keeps_its_rendering(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _upload(admin, b"docx bytes", "a.docx", DOCX)
    rendering = await _add_copy(aid, "convert", RENDERED)
    # Only the rendering: nothing to undo.
    assert not await _can_restore(admin, aid)
    assert (await _restore(admin, aid)).status_code == 404

    await _add_copy(aid, "ocr", RECOGNISED)
    await _add_copy(aid, "outline", RECOGNISED)
    assert (await _restore(admin, aid)).status_code == 200
    assert await _kinds(aid) == ["convert"]
    assert await _keys() == {await _key(aid), rendering}
    assert await _get(await _key(aid)) == b"docx bytes"
    assert await _served(admin, aid) == RENDERED
    # The text comes from the rendering again.
    assert await _run(jobs) == ["extract"]
    assert "rendered" in await _text(aid)


@pytest.mark.parametrize("with_copy", [False, True])
async def test_a_preserved_original_is_copied_back(
    admin: AsyncClient, with_copy: bool
) -> None:
    aid = await _upload(admin)
    await _keep_original(aid, original=SCAN, live=RECOGNISED)
    if with_copy:
        await _add_copy(aid, "outline", RECOGNISED)
    assert await _can_restore(admin, aid)

    assert (await _restore(admin, aid)).status_code == 200
    key = await _key(aid)
    assert await _served(admin, aid) == SCAN
    assert await _keys() == {key, storage.original_key(key)}
    assert (await _row(aid)).original_preserved_at is not None


async def test_nothing_to_undo_changes_nothing(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _upload(admin)
    jobs.clear()
    assert not await _can_restore(admin, aid)
    r = await _restore(admin, aid)
    assert r.status_code == 404
    assert "nothing to restore" in r.json()["detail"]
    assert jobs == []
    async with session_factory() as db:
        # A scan just uploaded still gets its first OCR.
        assert await db.get(AttachmentProcessing, aid) is None
        logged = AuditEvent.action == "processing.restore"
        assert await db.scalar(select(func.count()).where(logged)) == 0


async def test_highlights_and_notes_stay(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _processed(admin, jobs)
    base = f"/api/attachments/{aid}"
    r = await admin.post(
        f"{base}/annotations",
        json={
            "kind": "highlight",
            "page_number": 1,
            "rects": [[10, 20, 100, 12]],
            "color": "#ffd400",
            "text": "marked",
        },
    )
    assert r.status_code == 201, r.text
    item = (await admin.get(base)).json()["item_id"]
    r = await admin.post(f"/api/items/{item}/notes", json={"content_html": "<p>n</p>"})
    assert r.status_code == 201, r.text
    before = (await admin.get(f"{base}/annotations")).json()

    assert (await _restore(admin, aid)).status_code == 200
    await _run(jobs)
    assert len(before) == 1
    assert (await admin.get(f"{base}/annotations")).json() == before
    assert len((await admin.get(f"/api/items/{item}/notes")).json()) == 1


async def test_refused_to_the_owner_without_the_admin_role(
    client: AsyncClient,
) -> None:
    await login(client, "owner@example.com")
    aid = await _upload(client)
    await _add_copy(aid, "ocr", RECOGNISED)
    assert (await _restore(client, aid)).status_code == 403
    assert await _kinds(aid) == ["ocr"]
    assert await _served(client, aid) == RECOGNISED


# ── What runs afterwards ─────────────────────────────────────────────────


async def _text(aid: uuid.UUID) -> str:
    async with session_factory() as db:
        pages = await db.scalars(
            select(AttachmentPage.text).where(AttachmentPage.attachment_id == aid)
        )
        return " ".join(pages)


async def test_search_follows_and_no_job_starts_by_itself(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _processed(admin, jobs)
    assert "recognised" in await _text(aid)

    assert (await _restore(admin, aid)).status_code == 200
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        # Picked up by the backfill should the message be lost.
        assert att is not None and att.extraction_status == "pending"
    assert await _run(jobs) == ["extract"]

    assert (await _text(aid)).strip() == ""
    row = await _row(aid)
    # Both would start for a new upload like this one.
    assert row.needs_ocr and row.needs_outline
    assert (row.ocr_status, row.outline_status) == ("cancelled", "cancelled")
    assert await _served(admin, aid) == SCAN
    # Still listed among the files that need OCR, with its status.
    r = await admin.get(
        "/api/me/processing/attachments", params={"bucket": "needs_ocr"}
    )
    assert [(a["id"], a["ocr_status"]) for a in r.json()] == [(str(aid), "cancelled")]


@pytest.mark.parametrize("engine", ["ocr", "ocr_gpu"])
async def test_ocr_asked_for_afterwards_is_shown(
    admin: AsyncClient, jobs: list[Job], engine: str
) -> None:
    aid = await _processed(admin, jobs)
    await _restore(admin, aid)
    await _run(jobs)

    r = await admin.post(f"/api/attachments/{aid}/processing/{engine}")
    assert r.status_code == 200
    jobs[:] = [(engine, aid)]
    await RUN[engine](jobs.pop()[1])
    assert await _served(admin, aid) == RECOGNISED
    # The outline follows OCR, as always.
    await _run(jobs)
    assert await _statuses(aid) == ("done", "done")
    assert set(await _kinds(aid)) == {"ocr", "outline"}
    assert "recognised" in await _text(aid)


async def test_an_outline_asked_for_afterwards_is_shown(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    aid = await _upload(admin, RECOGNISED)
    await _run(jobs)
    await _restore(admin, aid)
    await _run(jobs)
    r = await admin.post(f"/api/attachments/{aid}/processing/outline")
    assert r.status_code == 200
    await _run(jobs)
    assert await _kinds(aid) == ["outline"]
    assert await _statuses(aid) == ("cancelled", "done")
    assert await _served(admin, aid) not in (SCAN, RECOGNISED)


# ── Runs under way ───────────────────────────────────────────────────────


@pytest.fixture
async def api_backend(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_db_client.HttpBackend]:
    """The backend of a worker outside the cluster, calling this app."""
    async with session_factory() as db:
        user = User(email="worker@example.com", display_name="Worker")
        db.add(user)
        await db.flush()
        minted = mint()
        db.add(
            ApiToken(
                user_id=user.id,
                name="worker",
                token_hash=minted.token_hash,
                prefix=minted.prefix,
                scopes=["worker"],
            )
        )
        await db.commit()
    real = httpx.AsyncClient

    def through_app(**_: Any) -> httpx.AsyncClient:
        return real(transport=ASGITransport(app=app), base_url="http://test")

    monkeypatch.setattr(httpx, "AsyncClient", through_app)
    yield _db_client.HttpBackend("http://test", minted.plaintext)


MOMENTS = ("before_running", "computing", "storing", "stored", "done")


@pytest.mark.parametrize("backend", ["sql", "api"])
@pytest.mark.parametrize("moment", MOMENTS)
@pytest.mark.parametrize("kind", ["ocr", "ocr_gpu", "outline"])
async def test_a_run_under_way_brings_nothing_back(
    admin: AsyncClient,
    jobs: list[Job],
    monkeypatch: pytest.MonkeyPatch,
    api_backend: _db_client.HttpBackend,
    kind: str,
    moment: str,
    backend: str,
) -> None:
    """The restore lands at one step of the run: after its first look at the
    status, while it computes, after the last look but before the copy is
    recorded, right after that, and after the finished status."""
    aid = await _upload(admin, RECOGNISED)
    await _add_copy(aid, "ocr", RECOGNISED)
    r = await admin.post(f"/api/attachments/{aid}/processing/{kind}")
    assert r.status_code == 200
    jobs.clear()

    worker = {"ocr": ocr, "ocr_gpu": olmocr, "outline": outline}[kind]
    db = _db_client.SqlBackend() if backend == "sql" else api_backend
    monkeypatch.setattr(worker, "get_db", lambda: db)
    restored = 0

    def restore_after(owner: object, name: str, nth: int = 1) -> None:
        real = getattr(owner, name)
        calls = 0

        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls, restored
            result = await real(*args, **kwargs)
            calls += 1
            if calls == nth:
                r = await _restore(admin, aid)
                assert r.status_code == 200, r.text
                restored += 1
            return result

        monkeypatch.setattr(owner, name, wrapped)

    if moment == "before_running":
        restore_after(db, "get_processing")
    elif moment == "computing":
        restore_after(worker, "fetch_file")
    elif moment == "storing":
        restore_after(worker, "put_file")
    elif moment == "stored":
        restore_after(db, "insert_derivation")
    else:
        # The first write is "running", the second the finished status.
        restore_after(db, "upsert_processing", nth=2)

    await RUN[kind](aid)
    assert restored == 1
    await _run(jobs)

    assert await _kinds(aid) == []
    assert await _keys() == {await _key(aid)}
    assert await _statuses(aid) == ("cancelled", "cancelled")
    row = await _row(aid)
    assert row.ocr_completed_at is row.outline_completed_at is None
    assert await _served(admin, aid) == RECOGNISED


# Whether the removed copy has headings, and what the restore comes right
# before: the run's first write, its two checks for a newer PDF, the new row
# (only with headings), and the finished status.
STEPS = [
    (headings, step, nth)
    for headings in (True, False)
    for step, nth in (
        ("upsert_processing", 1),
        ("latest_derivation", 2),
        ("latest_derivation", 3),
        ("insert_derivation", 1),
        ("upsert_processing", 2),
    )
    if headings or step != "insert_derivation"
]


@pytest.mark.parametrize("backend", ["sql", "api"])
@pytest.mark.parametrize("second_worker", [True, False])
@pytest.mark.parametrize(("headings", "step", "nth"), STEPS)
async def test_an_outline_asked_for_again_is_not_replaced_by_an_older_run(
    admin: AsyncClient,
    jobs: list[Job],
    monkeypatch: pytest.MonkeyPatch,
    api_backend: _db_client.HttpBackend,
    headings: bool,
    step: str,
    nth: int,
    second_worker: bool,
    backend: str,
) -> None:
    """A run has read an OCR copy. That is removed, and an outline of the
    upload asked for, which a second worker finishes before the first run
    goes on, or which waits until the first has ended."""
    upload = _pdf("uploaded")
    aid = await _upload(admin, upload)
    await _add_copy(aid, "ocr", RECOGNISED if headings else SCAN)
    url = f"/api/attachments/{aid}/processing/outline"
    assert (await admin.post(url)).status_code == 200
    jobs.clear()

    db = _db_client.SqlBackend() if backend == "sql" else api_backend
    monkeypatch.setattr(outline, "get_db", lambda: db)
    real = getattr(db, step)
    delete = storage.delete_objects
    removed: list[str] = []
    calls = 0

    async def later(keys: Any) -> None:
        removed.extend(keys)

    async def interrupted(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == nth:
            # A slow store: the first run can still read the removed copy.
            monkeypatch.setattr(storage, "delete_objects", later)
            assert (await _restore(admin, aid)).status_code == 200
            monkeypatch.setattr(storage, "delete_objects", delete)
            jobs.clear()
            assert (await admin.post(url)).status_code == 200
            if second_worker:
                assert await _run(jobs) == ["outline"]
        return await real(*args, **kwargs)

    monkeypatch.setattr(db, step, interrupted)
    await outline.outline_attachment(aid)
    assert calls >= nth
    await delete(removed)
    await _run(jobs)

    live = await _key(aid)
    async with session_factory() as session:
        copies = (
            await session.scalars(
                select(AttachmentDerivation).where(
                    AttachmentDerivation.attachment_id == aid
                )
            )
        ).all()
    assert [(c.kind, c.parent_storage_key) for c in copies] == [("outline", live)]
    assert await _keys() == {live, copies[0].storage_key}
    assert await _served(admin, aid) == await _get(copies[0].storage_key)
    assert await _statuses(aid) == ("cancelled", "done")
    shown = (await _row(aid)).outline_json
    assert shown
    assert all("uploaded" in entry["title"] for entry in shown)


@pytest.mark.parametrize("kind", ["ocr", "ocr_gpu"])
async def test_ocr_never_starts_from_a_copy_a_restore_deletes(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    aid = await _upload(admin)
    for made in ("ocr", "outline"):
        await _add_copy(aid, made, RECOGNISED)
    read: list[bytes] = []

    async def recognise(_aid: uuid.UUID, source: Path, target: Path) -> bool:
        read.append(source.read_bytes())  # noqa: ASYNC240
        target.write_bytes(RECOGNISED)  # noqa: ASYNC240
        return True

    monkeypatch.setattr(ocr, "_run_ocrmypdf_async", recognise)
    monkeypatch.setattr(olmocr, "_run_olmocr_async", recognise)
    await RUN[kind](aid)
    assert read == [SCAN]


@pytest.mark.parametrize("worker", [ocr, olmocr, outline])
async def test_a_run_given_up_after_a_restore_stays_cancelled(
    admin: AsyncClient, worker: Any
) -> None:
    aid = await _upload(admin)
    await _add_copy(aid, "ocr", RECOGNISED)
    await _restore(admin, aid)
    await worker.mark_failed_terminal(aid)
    assert await _statuses(aid) == ("cancelled", "cancelled")


async def test_an_extraction_under_way_does_not_undo_the_statuses(
    admin: AsyncClient, jobs: list[Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore arrives while extraction is about to upsert the
    processing row."""
    from sqlalchemy.dialects.postgresql import Insert as PgInsert

    aid = await _upload(admin)
    await _keep_original(aid, original=SCAN, live=SCAN)
    jobs.clear()
    restores: list[asyncio.Task[httpx.Response]] = []

    class Upserting(AsyncSession):
        async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
            if (
                not restores
                and isinstance(statement, PgInsert)
                and statement.table.name == "attachment_processing"
            ):
                restores.append(asyncio.create_task(_restore(admin, aid)))
                # Done by now, or waiting for this transaction.
                await asyncio.wait(restores, timeout=0.5)
            return await super().execute(statement, *args, **kwargs)

    with monkeypatch.context() as m:
        real = session_factory
        m.setattr(
            extract,
            "session_factory",
            lambda: Upserting(real.kw["bind"], expire_on_commit=False),
        )
        await extract.extract_attachment(aid)
        assert (await restores[0]).status_code == 200
    assert await _statuses(aid) == ("cancelled", "cancelled")
    await _run(jobs)
    assert await _kinds(aid) == []


# ── Storage and commit errors ────────────────────────────────────────────


async def _state(aid: uuid.UUID) -> tuple[object, ...]:
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        extraction = att.extraction_status
    return await _keys(), await _kinds(aid), await _statuses(aid), extraction


@pytest.mark.parametrize(
    ("broken", "code"), [("head_object", 503), ("copy_object", 502)]
)
async def test_a_storage_error_leaves_everything_as_it_was(
    admin: AsyncClient,
    jobs: list[Job],
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
    code: int,
) -> None:
    aid = await _processed(admin, jobs)
    await _keep_original(aid, original=SCAN, live=RECOGNISED)
    before = await _state(aid)

    async def fail(*_: object) -> None:
        raise GenericError("down")

    with monkeypatch.context() as m:
        m.setattr(storage, broken, fail)
        assert (await _restore(admin, aid)).status_code == code
    assert await _state(aid) == before
    assert await _get(await _key(aid)) == RECOGNISED
    assert jobs == []


async def test_an_object_that_cannot_be_deleted_does_not_fail_the_request(
    admin: AsyncClient, jobs: list[Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _processed(admin, jobs)
    tried = []

    async def fail(key: str) -> None:
        # Rows committed away and the extraction sent before the first one.
        tried.append((await _kinds(aid), list(jobs)))
        raise GenericError("down")

    monkeypatch.setattr(storage, "delete_object", fail)
    assert (await _restore(admin, aid)).status_code == 200
    assert len(tried) >= 2
    assert all(t == ([], [("extract", aid)]) for t in tried)
    assert await _served(admin, aid) == SCAN


async def test_a_failed_commit_deletes_and_sends_nothing(
    admin: AsyncClient, jobs: list[Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _processed(admin, jobs)
    before = await _state(aid)

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", failing_commit)
        with pytest.raises(RuntimeError, match="commit failed"):
            await _restore(admin, aid)
    assert await _state(aid) == before
    assert jobs == []


async def test_a_missing_preserved_original_still_restores(
    admin: AsyncClient, jobs: list[Job]
) -> None:
    """Recorded as preserved, but the object is gone: the copies still go."""
    aid = await _processed(admin, jobs)
    async with session_factory() as db:
        await db.execute(
            update(AttachmentProcessing)
            .where(AttachmentProcessing.attachment_id == aid)
            .values(original_preserved_at=utcnow())
        )
        await db.commit()
    assert (await _restore(admin, aid)).status_code == 200
    assert await _served(admin, aid) == SCAN
