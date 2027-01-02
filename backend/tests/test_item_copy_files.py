"""What the workers made of a file comes along when its item is copied,
and what they are still doing is queued again for the copy."""

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import obstore
import pytest
from httpx import AsyncClient
from obstore.exceptions import GenericError
from obstore.store import MemoryStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shelf.config import settings
from shelf.db import session_factory
from shelf.models import (
    Attachment,
    AttachmentDerivation,
    AttachmentPage,
    AttachmentProcessing,
)
from shelf.services import queue, storage
from shelf.worker import extract, outline

from .helpers import login, store_upload
from .test_outline_after_ocr import _pdf, _status

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
LATER = T0 + timedelta(hours=1)


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStore]:
    store = MemoryStore()
    storage._store = store

    async def fake_presign(key: str, *_: object, **__: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    yield store
    storage.reset_store()


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, uuid.UUID]]:
    """Jobs published, each only after its row was committed."""
    out: list[tuple[str, uuid.UUID]] = []

    def capture(kind: str) -> Any:
        async def fake(aid: uuid.UUID) -> bool:
            async with session_factory() as db:
                assert await db.get(Attachment, aid) is not None
            out.append((kind, aid))
            return True

        return fake

    for kind in ("extract", "convert", "ocr", "ocr_gpu", "outline"):
        monkeypatch.setattr(queue, f"publish_{kind}", capture(kind))
    return out


@dataclass
class Copy:
    att: Attachment
    proc: AttachmentProcessing | None
    # kind → derivation
    made: dict[str, AttachmentDerivation]
    pdf_status: str | None


@pytest.fixture
async def item_id(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    for slug in ("source", "target"):
        r = await client.post("/api/spaces", json={"name": slug, "slug": slug})
        assert r.status_code == 201, r.text
    r = await client.post(
        "/api/spaces/source/items",
        json={"item_type": "document", "data": {"title": "T"}},
    )
    return str(r.json()["id"])


async def _file(
    client: AsyncClient,
    item_id: str,
    filename: str,
    content_type: str,
    *,
    uploaded: bool = True,
    status: str | None = None,
    extracted_at: datetime | None = None,
    text: str | None = None,
    proc: dict[str, Any] | None = None,
    made: tuple[str, ...] = (),
    made_at: datetime = T0,
    bodies: dict[str, bytes] | None = None,
) -> uuid.UUID:
    """A source file in the given state; `made` are its renderings, each
    produced from the one before. `bodies` are the stored objects by kind,
    `live` being the upload, where a placeholder won't do."""
    bodies = bodies or {}
    r = await client.post(
        f"/api/items/{item_id}/attachments",
        json={"filename": filename, "content_type": content_type},
    )
    aid = uuid.UUID(r.json()["attachment"]["id"])
    if not uploaded:
        return aid
    key = await store_upload(aid, bodies.get("live", b"live"))
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        att.uploaded_at = T0
        att.extraction_status = status
        att.extracted_at = extracted_at
        att.text_content = text
        if text is not None:
            db.add(AttachmentPage(attachment_id=aid, page_number=1, text=text))
        if proc is not None:
            db.add(AttachmentProcessing(attachment_id=aid, **proc))
        parent = key
        for kind in made:
            derived = storage.derived_key(key, kind)
            await obstore.put_async(
                storage.get_store(), derived, bodies.get(kind, kind.encode())
            )
            db.add(
                AttachmentDerivation(
                    attachment_id=aid,
                    kind=kind,
                    storage_key=derived,
                    parent_storage_key=parent,
                    engine=f"{kind}/1",
                    created_at=made_at,
                )
            )
            parent = derived
        await db.commit()
    return aid


async def _body(key: str) -> bytes:
    res = await obstore.get_async(storage.get_store(), key)
    return bytes(await res.bytes_async())


async def _copy(client: AsyncClient, item_id: str) -> Copy:
    r = await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    assert r.status_code == 201, r.text
    new_item = r.json()["item_id"]
    [listed] = (await client.get(f"/api/items/{new_item}/attachments")).json()
    async with session_factory() as db:
        att = await db.get(Attachment, uuid.UUID(listed["id"]))
        assert att is not None
        rows = (
            await db.execute(
                select(AttachmentDerivation).where(
                    AttachmentDerivation.attachment_id == att.id
                )
            )
        ).scalars()
        return Copy(
            att=att,
            proc=await db.get(AttachmentProcessing, att.id),
            made={d.kind: d for d in rows},
            pdf_status=listed["pdf_status"],
        )


async def test_a_converted_document_stays_converted(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(
        client, item_id, "a.docx", DOCX,
        status="extracted", extracted_at=LATER, text="words",
        proc={"convert_status": "done", "convert_engine": "convert/1", "page_count": 1},
        made=("convert",),
    )
    copy = await _copy(client, item_id)
    assert copy.pdf_status == "converted"
    rendering = copy.made["convert"]
    # Its own object, under its own attachment.
    assert rendering.storage_key.startswith(storage.derived_prefix(copy.att.storage_key))
    assert rendering.parent_storage_key == copy.att.storage_key
    assert await _body(rendering.storage_key) == b"convert"
    assert copy.proc is not None
    assert (copy.proc.convert_status, copy.proc.page_count) == ("done", 1)
    assert sent == []


@pytest.mark.parametrize("status", ["queued", "running"])
async def test_an_image_not_rendered_yet_is_queued(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]], status: str
) -> None:
    await _file(
        client, item_id, "a.png", "image/png",
        status="pending", proc={"convert_status": status},
    )
    copy = await _copy(client, item_id)
    assert copy.pdf_status == "converting"
    assert copy.proc is not None and copy.proc.convert_status == "queued"
    assert copy.att.extraction_status == "pending"
    assert sent == [("convert", copy.att.id)]


async def test_a_rendered_image_waiting_for_extraction_is_not_rendered_again(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(
        client, item_id, "a.png", "image/png",
        status="pending", proc={"convert_status": "done"}, made=("convert",),
    )
    copy = await _copy(client, item_id)
    assert copy.pdf_status == "converted"
    assert sent == [("extract", copy.att.id)]


async def test_a_failed_conversion_stays_failed(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(
        client, item_id, "a.docx", DOCX,
        status="skipped", extracted_at=LATER,
        proc={"convert_status": "failed", "convert_error": "unreadable"},
    )
    copy = await _copy(client, item_id)
    assert copy.pdf_status == "failed"
    assert copy.proc is not None and copy.proc.convert_error == "unreadable"
    assert sent == []


@pytest.mark.parametrize("status", ["pending", None])
async def test_a_pdf_waiting_for_extraction_is_queued(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    status: str | None,
) -> None:
    await _file(client, item_id, "a.pdf", PDF, status=status)
    copy = await _copy(client, item_id)
    assert copy.att.extraction_status == "pending"
    assert sent == [("extract", copy.att.id)]


async def test_a_failed_extraction_stays_failed(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(client, item_id, "a.pdf", PDF, status="failed", extracted_at=LATER)
    copy = await _copy(client, item_id)
    assert copy.att.extraction_status == "failed"
    assert sent == []


async def test_a_scan_keeps_its_text_layer_and_outline(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    source = await _file(
        client, item_id, "scan.pdf", PDF,
        status="extracted", extracted_at=LATER, text="read by ocr",
        proc={
            "needs_ocr": True,
            "ocr_status": "done",
            "outline_status": "done",
            "outline_json": [{"title": "One", "page": 1}],
            "original_preserved_at": T0,
        },
        made=("ocr", "outline"),
    )
    async with session_factory() as db:
        row = await db.get(Attachment, source)
        assert row is not None
        await obstore.put_async(
            storage.get_store(), storage.original_key(row.storage_key), b"first"
        )
    copy = await _copy(client, item_id)
    ocr, outline = copy.made["ocr"], copy.made["outline"]
    assert await _body(ocr.storage_key) == b"ocr"
    assert await _body(outline.storage_key) == b"outline"
    # The lineage points at the copy's own objects.
    assert ocr.parent_storage_key == copy.att.storage_key
    assert outline.parent_storage_key == ocr.storage_key
    assert ocr.created_at == T0
    assert await _body(storage.original_key(copy.att.storage_key)) == b"first"
    assert copy.proc is not None
    assert copy.proc.ocr_status == "done"
    assert copy.proc.outline_json == [{"title": "One", "page": 1}]
    assert copy.proc.original_preserved_at == T0
    assert copy.att.text_content == "read by ocr"
    assert sent == []


async def test_a_scan_whose_ocr_text_is_not_read_yet_is_extracted(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    """OCR done, the extraction that follows it not: the row says `empty`."""
    await _file(
        client, item_id, "scan.pdf", PDF,
        status="empty", extracted_at=T0,
        proc={"needs_ocr": True, "ocr_status": "done"},
        made=("ocr",), made_at=LATER,
    )
    copy = await _copy(client, item_id)
    assert sent == [("extract", copy.att.id)]


@pytest.mark.parametrize(
    ("status", "proc", "made", "jobs"),
    [
        # OCR goes on to the outline by itself.
        (
            "empty",
            {"needs_ocr": True, "ocr_status": "running", "outline_status": "queued"},
            (),
            ["ocr"],
        ),
        # Extraction queues the OCR the file needs.
        ("pending", {"needs_ocr": True, "ocr_status": "queued"}, (), ["extract"]),
        # A repeat run, with a result already there to copy.
        ("extracted", {"ocr_status": "running"}, ("ocr",), []),
        ("extracted", {"outline_status": "queued"}, (), ["outline"]),
        ("extracted", {"ocr_status": "failed"}, (), []),
    ],
)
async def test_jobs_under_way_are_sent_once(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    status: str,
    proc: dict[str, Any],
    made: tuple[str, ...],
    jobs: list[str],
) -> None:
    await _file(
        client, item_id, "a.pdf", PDF,
        status=status, extracted_at=LATER, proc=proc, made=made,
    )
    copy = await _copy(client, item_id)
    assert sent == [(kind, copy.att.id) for kind in jobs]
    assert copy.proc is not None
    assert "running" not in (copy.proc.ocr_status, copy.proc.outline_status)


async def _scan_with_unread_ocr(
    client: AsyncClient,
    item_id: str,
    bookmarks: int,
    *,
    outline_status: str,
    needs_outline: bool = True,
    made: tuple[str, ...] = ("ocr",),
) -> uuid.UUID:
    """OCR done, its text not read yet. The bookmarks are in the OCR copy
    only, so counting them means having read that one."""
    toc = [[1, f"Part {n}", n] for n in range(1, bookmarks + 1)]
    return await _file(
        client, item_id, "scan.pdf", PDF,
        status="empty", extracted_at=T0,
        proc={
            "needs_ocr": True,
            "ocr_status": "done",
            "needs_outline": needs_outline,
            "outline_status": outline_status,
        },
        made=made, made_at=LATER,
        # Long enough for few bookmarks to count as a missing outline.
        bodies={"live": _pdf(pages=40), "ocr": _pdf(toc, pages=40)},
    )


@pytest.mark.parametrize("status", ["queued", "running"])
@pytest.mark.parametrize("needs_outline", [True, False])
@pytest.mark.parametrize("bookmarks", [0, 1, 5])
async def test_extracting_the_copy_goes_on_to_the_outline_it_waits_for(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    bookmarks: int,
    needs_outline: bool,
    status: str,
) -> None:
    """The copy leaves the outline to the extraction, which has to send it
    even if the OCR copy has bookmarks enough not to need one."""
    source = await _scan_with_unread_ocr(
        client, item_id, bookmarks,
        outline_status=status, needs_outline=needs_outline,
    )

    copy = await _copy(client, item_id)
    assert sent == [("extract", copy.att.id)]
    assert await _status(copy.att.id) == "queued"

    sent.clear()
    await extract.extract_attachment(copy.att.id)
    assert sent == [("outline", copy.att.id)]
    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, copy.att.id)
        assert proc is not None and proc.toc_entry_count == bookmarks

    await outline.outline_attachment(copy.att.id)
    assert await _status(copy.att.id) == "done"
    assert await _status(source) == status


@pytest.mark.parametrize("bookmarks", [0, 1, 5])
async def test_extracting_the_copy_does_not_repeat_a_finished_outline(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    bookmarks: int,
) -> None:
    await _scan_with_unread_ocr(
        client, item_id, bookmarks, outline_status="done", made=("ocr", "outline")
    )

    copy = await _copy(client, item_id)
    assert sent == [("extract", copy.att.id)]

    sent.clear()
    await extract.extract_attachment(copy.att.id)
    assert sent == []
    assert await _status(copy.att.id) == "done"


async def test_an_extracted_pdf_needs_no_job(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(
        client, item_id, "a.pdf", PDF,
        status="extracted", extracted_at=LATER, text="words",
        proc={"page_count": 1, "assessed_at": T0},
    )
    copy = await _copy(client, item_id)
    assert copy.att.extraction_status == "extracted"
    assert copy.proc is not None and copy.proc.page_count == 1
    assert sent == []


async def test_a_pending_upload_gets_no_job(
    client: AsyncClient, item_id: str, sent: list[tuple[str, uuid.UUID]]
) -> None:
    await _file(client, item_id, "a.pdf", PDF, uploaded=False)
    copy = await _copy(client, item_id)
    assert copy.att.uploaded_at is None
    assert copy.proc is None
    assert sent == []


async def _assert_nothing_copied(client: AsyncClient) -> None:
    listed = (await client.get("/api/spaces/target/items")).json()
    assert listed["items"] == []


async def test_a_rendering_that_cannot_be_copied_drops_the_copy(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "first.pdf", PDF, status="pending")
    await _file(
        client, item_id, "a.docx", DOCX,
        status="pending", proc={"convert_status": "done"}, made=("convert",),
    )
    real = storage.copy_object

    async def failing(src: str, dst: str) -> None:
        if "/derived/" in src:
            raise OSError("store down")
        await real(src, dst)

    monkeypatch.setattr(storage, "copy_object", failing)
    r = await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    assert r.status_code == 502, r.text
    assert "a.docx" in r.json()["detail"]
    await _assert_nothing_copied(client)
    assert sent == []


async def _scan_with_lost_original(client: AsyncClient, item_id: str) -> str:
    """Marked as having a preserved original, without the object for it.
    Returns that object's key."""
    aid = await _file(
        client, item_id, "scan.pdf", PDF,
        status="extracted", extracted_at=LATER,
        proc={"ocr_status": "done", "original_preserved_at": T0}, made=("ocr",),
    )
    async with session_factory() as db:
        row = await db.get(Attachment, aid)
        assert row is not None
        return storage.original_key(row.storage_key)


async def test_a_missing_original_does_not_stop_the_copy(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    lost = await _scan_with_lost_original(client, item_id)
    copy = await _copy(client, item_id)
    assert await _body(copy.att.storage_key) == b"live"
    assert await _body(copy.made["ocr"].storage_key) == b"ocr"
    assert copy.proc is not None
    assert copy.proc.ocr_status == "done"
    # Set, it would offer a restore that has nothing to restore from.
    assert copy.proc.original_preserved_at is None
    assert [r.levelname for r in caplog.records if lost in r.getMessage()] == [
        "WARNING"
    ]
    assert sent == []


@pytest.mark.parametrize("failing", ["head_object", "copy_object"])
async def test_an_original_storage_gives_no_answer_for_drops_the_copy(
    client: AsyncClient,
    item_id: str,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    key = await _scan_with_lost_original(client, item_id)
    await obstore.put_async(storage.get_store(), key, b"first")
    real = getattr(storage, failing)

    async def fail(src: str, *rest: str) -> Any:
        if src == key:
            raise GenericError("store down")
        return await real(src, *rest)

    monkeypatch.setattr(storage, failing, fail)
    r = await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    assert r.status_code == 502, r.text
    assert "scan.pdf" in r.json()["detail"]
    await _assert_nothing_copied(client)


async def test_no_job_is_sent_when_the_commit_fails(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "a.pdf", PDF, status="pending")

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", failing_commit)
        with pytest.raises(RuntimeError, match="commit failed"):
            await client.post(
                f"/api/items/{item_id}/copy", json={"target_slug": "target"}
            )
    await _assert_nothing_copied(client)
    assert sent == []


async def _stored_keys() -> set[str]:
    return {
        meta["path"]
        for meta in await obstore.list(storage.get_store()).collect_async()
    }


async def test_mid_copy_storage_failure_cleans_up_objects_and_hides_raw_error(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "first.pdf", PDF, status="pending")
    await _file(
        client,
        item_id,
        "a.docx",
        DOCX,
        status="pending",
        proc={"convert_status": "done"},
        made=("convert",),
    )
    before = await _stored_keys()
    real = storage.copy_object

    async def failing(src: str, dst: str) -> None:
        if "/derived/" in src:
            raise OSError("internal-endpoint.s3.local: refused")
        await real(src, dst)

    monkeypatch.setattr(storage, "copy_object", failing)
    r = await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert "a.docx" in detail
    assert "internal-endpoint.s3.local" not in detail
    assert "refused" not in detail
    await _assert_nothing_copied(client)
    assert sent == []
    assert await _stored_keys() == before


@pytest.mark.parametrize("failing", ["head_object", "copy_object"])
async def test_original_copy_failure_cleans_up_objects_and_hides_raw_error(
    client: AsyncClient,
    item_id: str,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    key = await _scan_with_lost_original(client, item_id)
    await obstore.put_async(storage.get_store(), key, b"first")
    before = await _stored_keys()
    real = getattr(storage, failing)

    async def fail(src: str, *rest: str) -> Any:
        if src == key:
            raise GenericError("https://internal-s3.local:3900/bucket: secret-detail")
        return await real(src, *rest)

    monkeypatch.setattr(storage, failing, fail)
    r = await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert "scan.pdf" in detail
    assert "internal-s3.local" not in detail
    assert "secret-detail" not in detail
    await _assert_nothing_copied(client)
    assert await _stored_keys() == before


async def test_commit_failure_discards_only_uncommitted_objects(
    client: AsyncClient,
    item_id: str,
    sent: list[tuple[str, uuid.UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "a.pdf", PDF, status="pending")
    before = await _stored_keys()

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", failing_commit)
        with pytest.raises(RuntimeError, match="commit failed"):
            await client.post(
                f"/api/items/{item_id}/copy", json={"target_slug": "target"}
            )
    await _assert_nothing_copied(client)
    assert sent == []
    assert await _stored_keys() == before

    # If the commit actually landed before raising (e.g. dropped ack), the
    # surviving item's copied objects must be kept rather than deleted.
    real_commit = AsyncSession.commit

    async def commit_then_fail(self: AsyncSession) -> None:
        await real_commit(self)
        raise RuntimeError("connection lost after commit")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", commit_then_fail)
        with pytest.raises(RuntimeError, match="connection lost after commit"):
            await client.post(
                f"/api/items/{item_id}/copy", json={"target_slug": "target"}
            )
    listed = (await client.get("/api/spaces/target/items")).json()["items"]
    assert len(listed) == 1
    [copied_att] = (
        await client.get(f"/api/items/{listed[0]['id']}/attachments")
    ).json()
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(copied_att["id"]))
        assert row is not None
        assert row.storage_key in await _stored_keys()
        assert await _body(row.storage_key) == b"live"


async def test_request_cancellation_mid_copy_cleans_up_objects(
    client: AsyncClient,
    item_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "first.pdf", PDF, status="pending")
    await _file(client, item_id, "second.pdf", PDF, status="pending")
    before = await _stored_keys()
    real = storage.copy_object
    calls = 0

    async def cancel_second(src: str, dst: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError()
        await real(src, dst)

    monkeypatch.setattr(storage, "copy_object", cancel_second)
    with pytest.raises(asyncio.CancelledError):
        await client.post(f"/api/items/{item_id}/copy", json={"target_slug": "target"})
    await _assert_nothing_copied(client)
    assert await _stored_keys() == before


async def test_broken_db_rollback_still_cleans_up_objects_and_preserves_502(
    client: AsyncClient,
    item_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _file(client, item_id, "first.pdf", PDF, status="pending")
    await _file(client, item_id, "second.pdf", PDF, status="pending")
    before = await _stored_keys()
    real = storage.copy_object
    calls = 0

    async def fail_second(src: str, dst: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("s3.internal: connection reset")
        await real(src, dst)

    async def broken_rollback(self: AsyncSession) -> None:
        raise RuntimeError("database connection already closed")

    with monkeypatch.context() as m:
        m.setattr(storage, "copy_object", fail_second)
        m.setattr(AsyncSession, "rollback", broken_rollback)
        r = await client.post(
            f"/api/items/{item_id}/copy", json={"target_slug": "target"}
        )
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert "second.pdf" in detail
    assert "s3.internal" not in detail
    await _assert_nothing_copied(client)
    assert await _stored_keys() == before
