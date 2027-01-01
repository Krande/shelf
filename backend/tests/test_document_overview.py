"""Counts, lists and rescans over PDFs and the files shelf converts.

A converted upload goes through the same reading, OCR and outline as a
PDF once it is rendered, so the overviews cover it too, and a rendering
that failed or waits is a state of its own there.
"""

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore
from sqlalchemy import select, text

from shelf.db import session_factory
from shelf.models import (
    Attachment,
    AttachmentDerivation,
    AttachmentProcessing,
    Item,
    Space,
    SpaceMembership,
)
from shelf.scripts import backfill_extract
from shelf.services import queue, storage

from .helpers import get_me, login

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
GENERIC = "application/octet-stream"

CONVERT_STAGES = ("convert_queued", "convert_running", "convert_failed")


@pytest.fixture(autouse=True)
def memory_store() -> Iterator[None]:
    storage._store = MemoryStore()
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def published(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, uuid.UUID]]:
    jobs: list[tuple[str, uuid.UUID]] = []

    def record(kind: str) -> Any:
        async def publish(aid: uuid.UUID) -> bool:
            jobs.append((kind, aid))
            return True

        return publish

    for kind in ("extract", "convert"):
        monkeypatch.setattr(queue, f"publish_{kind}", record(kind))
    return jobs


@pytest.fixture
async def space_id(client: AsyncClient) -> uuid.UUID:
    await login(client, "alice@example.com")
    owner = uuid.UUID((await get_me(client))["id"])
    async with session_factory() as db:
        found = await db.scalar(select(Space.id).where(Space.owner_id == owner))
    assert found is not None
    return found


async def _file(
    space_id: uuid.UUID,
    filename: str,
    content_type: str,
    status: str | None,
    *,
    rendered: bool = False,
    uploaded: bool = True,
    **processing: Any,
) -> uuid.UUID:
    """One uploaded file; `processing` makes its processing row."""
    async with session_factory() as db:
        item = Item(space_id=space_id, item_type="document", data={"title": filename})
        db.add(item)
        await db.flush()
        att = Attachment(
            item_id=item.id,
            storage_key=f"key-{item.id}",
            filename=filename,
            content_type=content_type,
            uploaded_at=datetime.now(UTC) if uploaded else None,
            extraction_status=status,
            extracted_at=datetime.now(UTC),
        )
        db.add(att)
        await db.flush()
        if processing:
            db.add(AttachmentProcessing(attachment_id=att.id, **processing))
        if rendered:
            db.add(
                AttachmentDerivation(
                    attachment_id=att.id,
                    kind="convert",
                    storage_key=f"{att.storage_key}/derived/convert-1.pdf",
                    parent_storage_key=att.storage_key,
                    engine="test",
                )
            )
        await db.commit()
        return att.id


async def _states(aid: uuid.UUID) -> tuple[str | None, str | None, str | None]:
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        proc = await db.get(AttachmentProcessing, aid)
        assert att is not None
        return (
            att.extraction_status,
            proc.convert_status if proc else None,
            proc.convert_error if proc else None,
        )


async def _get(client: AsyncClient, path: str, **params: Any) -> Any:
    r = await client.get(f"/api/me/{path}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _rescan(client: AsyncClient, *statuses: str | None) -> dict[str, int]:
    r = await client.post(
        "/api/me/extraction/rescan", json={"statuses": list(statuses)} if statuses else {}
    )
    assert r.status_code == 200, r.text
    result: dict[str, int] = r.json()
    return result


async def _three_failures(space_id: uuid.UUID) -> dict[str, uuid.UUID]:
    """Beside one file shelf can't convert."""
    await _file(space_id, "notes.txt", "text/plain", "skipped")
    return {
        "unread": await _file(
            space_id, "a.docx", DOCX, "failed", rendered=True, convert_status="done"
        ),
        "unrendered": await _file(
            space_id,
            "b.docx",
            DOCX,
            "skipped",
            convert_status="failed",
            convert_error="RuntimeError: made-up reason",
        ),
        "generic": await _file(space_id, "c.pdf", GENERIC, "failed"),
    }


async def test_extraction_overview_covers_every_document(
    client: AsyncClient, space_id: uuid.UUID
) -> None:
    files = await _three_failures(space_id)
    s = await _get(client, "extraction/stats")
    assert (s["failed"], s["skipped"], s["total_pdfs"]) == (2, 1, 3)
    listed = await _get(client, "extraction/attachments")
    assert {r["id"] for r in listed} == {str(f) for f in files.values()}
    failed = await _get(client, "extraction/attachments", status="failed")
    assert {r["id"] for r in failed} == {str(files["unread"]), str(files["generic"])}


async def test_processing_overview_covers_every_document(
    client: AsyncClient, space_id: uuid.UUID
) -> None:
    files = await _three_failures(space_id)
    s = await _get(client, "processing/stats")
    assert s["total_pdfs"] == 3
    assert s["convert_failed"] == 1
    # The converter's own row doesn't make a file read: "unread" waits for
    # reading as much as the PDF that has no row at all.
    assert (s["assessed"], s["not_assessed"]) == (0, 2)

    rows = {r["id"]: r for r in await _get(client, "processing/attachments")}
    assert rows.keys() == {str(f) for f in files.values()}
    shown = {
        name: (
            rows[str(aid)]["convert_status"],
            rows[str(aid)]["convert_error"],
            rows[str(aid)]["has_pdf"],
        )
        for name, aid in files.items()
    }
    assert shown == {
        "unread": ("done", None, True),
        "unrendered": ("failed", "RuntimeError: made-up reason", False),
        "generic": ("untouched", None, True),
    }


async def test_processing_stages_add_up_and_match_their_lists(
    client: AsyncClient, space_id: uuid.UUID
) -> None:
    read = {"assessed_at": datetime.now(UTC)}
    expected: dict[str, set[uuid.UUID]] = {
        "convert_queued": {
            await _file(space_id, "q.docx", DOCX, "pending", convert_status="queued"),
            # Read before; now it is being rendered again.
            await _file(
                space_id,
                "again.docx",
                DOCX,
                "pending",
                rendered=True,
                convert_status="queued",
                ocr_status="done",
                **read,
            ),
        },
        "convert_running": {
            await _file(space_id, "r.png", "image/png", "pending", convert_status="running")
        },
        "convert_failed": {
            await _file(space_id, "f.xlsx", GENERIC, "skipped", convert_status="failed")
        },
        "not_assessed": {
            await _file(space_id, "new.pdf", "application/pdf", "pending"),
            await _file(space_id, "old.docx", DOCX, "skipped"),
            await _file(
                space_id, "unread.docx", DOCX, "pending", rendered=True, convert_status="done"
            ),
        },
    }
    assessed = {
        await _file(space_id, "p.pdf", "application/pdf", "extracted", **read),
        # A row made before reading counted as assessed for a PDF already.
        await _file(space_id, "stub.pdf", "application/pdf", "pending", ocr_status="queued"),
        await _file(
            space_id,
            "ok.docx",
            DOCX,
            "extracted",
            rendered=True,
            convert_status="done",
            **read,
        ),
    }
    await _file(space_id, "n.zip", "application/zip", "skipped")
    await _file(space_id, "half.docx", DOCX, None, uploaded=False)

    s = await _get(client, "processing/stats")
    assert {k: s[k] for k in expected} == {k: len(v) for k, v in expected.items()}
    assert s["assessed"] == len(assessed)
    assert s["total_pdfs"] == 10
    assert s["total_pdfs"] == s["assessed"] + s["not_assessed"] + sum(s[k] for k in CONVERT_STAGES)
    for job in ("ocr", "outline"):
        states = ("untouched", "queued", "running", "done", "failed")
        assert sum(s[f"{job}_{state}"] for state in states) == s["total_pdfs"]

    for bucket, files in expected.items():
        listed = await _get(client, "processing/attachments", bucket=bucket)
        assert {r["id"] for r in listed} == {str(f) for f in files}, bucket


async def test_rescan_of_failed_ones_reads_or_renders_again(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    files = await _three_failures(space_id)
    assert await _rescan(client, "failed") == {"selected": 3, "enqueued": 3}
    assert set(published) == {
        ("extract", files["unread"]),
        ("convert", files["unrendered"]),
        ("extract", files["generic"]),
    }
    assert await _states(files["unread"]) == ("pending", "done", None)
    assert await _states(files["unrendered"]) == ("pending", "queued", None)
    assert await _states(files["generic"]) == ("pending", None, None)

    # Asked again at once, there is nothing failed left.
    published.clear()
    assert await _rescan(client, "failed") == {"selected": 0, "enqueued": 0}
    assert published == []


async def test_two_rescans_at_once_start_one_job_a_file(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    files = await _three_failures(space_id)
    results = await asyncio.gather(*(_rescan(client, "failed") for _ in range(4)))
    assert sum(r["selected"] for r in results) == 3
    assert sorted(aid for _, aid in published) == sorted(files.values())


async def test_default_rescan_leaves_healthy_failed_and_running_files_alone(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    await _three_failures(space_id)
    await _file(space_id, "ok.docx", DOCX, "extracted", rendered=True, convert_status="done")
    await _file(space_id, "q.docx", DOCX, "pending", convert_status="queued")
    await _file(space_id, "r.docx", DOCX, "pending", rendered=True, convert_status="running")
    never = await _file(space_id, "never.docx", DOCX, None)
    waiting = await _file(space_id, "w.docx", DOCX, "pending", rendered=True, convert_status="done")
    generic = await _file(space_id, "g.pdf", GENERIC, None)

    assert await _rescan(client) == {"selected": 3, "enqueued": 3}
    assert set(published) == {("convert", never), ("extract", waiting), ("extract", generic)}


async def test_rescan_of_skipped_ones_renders_what_never_was(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    files = await _three_failures(space_id)
    old = await _file(space_id, "old.pptx", GENERIC, "skipped")
    # Its last rendering failed; the one before doesn't make it healthy.
    again = await _file(
        space_id, "again.docx", DOCX, "skipped", rendered=True, convert_status="failed"
    )
    assert (await _rescan(client, "skipped"))["selected"] == 3
    assert set(published) == {
        ("convert", files["unrendered"]),
        ("convert", old),
        ("convert", again),
    }


async def test_asking_for_extracted_ones_reads_without_rendering(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    ok = await _file(space_id, "ok.docx", DOCX, "extracted", rendered=True, convert_status="done")
    assert (await _rescan(client, "extracted"))["selected"] == 1
    assert published == [("extract", ok)]


async def test_overviews_and_rescans_keep_to_the_users_spaces(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    await _three_failures(space_id)
    await login(client, "bob@example.com")
    bob = uuid.UUID((await get_me(client))["id"])
    assert (await _get(client, "extraction/stats"))["total_pdfs"] == 0
    assert (await _get(client, "processing/stats"))["total_pdfs"] == 0
    assert await _get(client, "processing/attachments", bucket="convert_failed") == []

    async with session_factory() as db:
        db.add(SpaceMembership(space_id=space_id, user_id=bob, role="viewer"))
        await db.commit()
    assert (await _get(client, "processing/stats"))["convert_failed"] == 1
    assert await _rescan(client, "failed", "skipped") == {"selected": 0, "enqueued": 0}
    assert published == []


async def test_backfill_renders_only_what_has_no_rendering(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    await _three_failures(space_id)
    old = await _file(space_id, "old.docx", DOCX, "skipped")
    lost = await _file(space_id, "lost.png", GENERIC, "pending", convert_status="queued")
    await _file(space_id, "copied.docx", DOCX, "extracted", rendered=True)
    await _file(space_id, "r.docx", DOCX, "pending", rendered=True, convert_status="running")
    await _file(space_id, "g.pdf", GENERIC, "extracted")
    await backfill_extract.main()
    assert {aid for kind, aid in published if kind == "convert"} == {old, lost}


async def test_backfill_sends_a_lost_conversion_of_a_rendered_file_again(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    lost = await _file(
        space_id, "again.docx", DOCX, "pending", rendered=True, convert_status="queued"
    )
    # A rendering and no processing row: only its reading is due.
    copied = await _file(space_id, "copied.docx", DOCX, "pending", rendered=True)
    await backfill_extract.main()
    assert sorted(published) == sorted([("convert", lost), ("extract", copied)])


async def test_more_files_than_one_statement_takes_parameters(
    client: AsyncClient, space_id: uuid.UUID, published: list[tuple[str, uuid.UUID]]
) -> None:
    """The database driver refuses more than 32,767 of them."""
    count = 33_000
    item = await _file(space_id, "notes.txt", "text/plain", "skipped")
    async with session_factory() as db:
        await db.execute(
            text(
                """
                WITH files AS (
                    INSERT INTO attachments
                        (id, item_id, storage_key, filename, content_type, uploaded_at,
                         extraction_status, created_at, updated_at)
                    SELECT gen_random_uuid(), a.item_id, 'many-' || n, n || '.docx', '',
                           now(), 'failed', now(), now()
                    FROM attachments a, generate_series(1, :count) n
                    WHERE a.id = :like
                    RETURNING id, storage_key
                )
                INSERT INTO attachment_derivation
                    (id, attachment_id, kind, storage_key, parent_storage_key, engine,
                     created_at)
                SELECT gen_random_uuid(), id, 'convert', storage_key || '/pdf', storage_key,
                       'test', now()
                FROM files
                """
            ),
            {"count": count, "like": item},
        )
        await db.commit()

    await backfill_extract.main()
    assert published == []
    assert await _rescan(client, "failed") == {"selected": count, "enqueued": count}
    assert {kind for kind, _ in published} == {"extract"}
