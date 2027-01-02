"""Manual OCR/outline trigger + per-bucket admin listing.

Mirrors the extraction-admin tests in shape: register a PDF, exercise
the admin endpoint, assert state transitions on the
``attachment_processing`` row. The publish path is monkeypatched so
NATS isn't required.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.config import settings
from shelf.services import storage

from .helpers import store_upload


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def fake_presign(key: str, **_: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def _everyone_is_an_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Re-processing is admin-only; these tests are about what it does.

    The role gate has its own tests. Granting it here keeps each test
    below exercising the behaviour it was written for -- including the
    isolation one, which is the more interesting guarantee now: being an
    admin still does not reach an attachment in a space you cannot read.
    """
    monkeypatch.setattr(settings, "dev_login_role", "admin")


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    await client.post("/auth/dev-login", json={"email": email})
    me = (await client.get("/api/me")).json()
    return f"u-{me['id'].replace('-', '')[:8]}"


async def _make_pdf_attachment(client: AsyncClient, slug: str) -> dict:
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "p.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    # Mark uploaded so the admin scope filter picks the row up.
    await store_upload(att["id"])
    await client.post(f"/api/attachments/{att['id']}/complete")
    return att


async def test_trigger_ocr_marks_queued_and_publishes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shelf.api import processing as proc_api
    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    captured: list[uuid.UUID] = []

    async def fake_publish_ocr(aid: uuid.UUID) -> bool:
        captured.append(aid)
        return True

    monkeypatch.setattr(proc_api.queue, "publish_ocr", fake_publish_ocr)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug)

    r = await client.post(f"/api/attachments/{att['id']}/processing/ocr")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job"] == "ocr"
    assert body["enqueued"] is True
    assert body["attachment_id"] == att["id"]

    assert captured == [uuid.UUID(att["id"])]
    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert proc is not None
        assert proc.ocr_status == "queued"
        # ocr_engine is left null on trigger; the worker writes its
        # versioned label when the run starts.
        assert proc.ocr_engine is None


async def test_trigger_outline_marks_queued_and_publishes(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shelf.api import processing as proc_api
    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    captured: list[uuid.UUID] = []

    async def fake_publish_outline(aid: uuid.UUID) -> bool:
        captured.append(aid)
        return True

    monkeypatch.setattr(
        proc_api.queue, "publish_outline", fake_publish_outline
    )

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug)

    r = await client.post(
        f"/api/attachments/{att['id']}/processing/outline"
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job"] == "outline"
    assert body["enqueued"] is True

    assert captured == [uuid.UUID(att["id"])]
    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert proc is not None
        assert proc.outline_status == "queued"
        # outline_engine is left null on trigger; the worker writes
        # its versioned label when the run starts.
        assert proc.outline_engine is None


async def test_trigger_ocr_isolates_users(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob can't trigger OCR on Alice's attachment, admin or not."""
    from shelf.api import processing as proc_api

    async def fake(_: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(proc_api.queue, "publish_ocr", fake)

    a_slug = await _login(client)
    a_att = await _make_pdf_attachment(client, a_slug)

    await client.post("/auth/dev-login", json={"email": "bob@example.com"})
    r = await client.post(
        f"/api/attachments/{a_att['id']}/processing/ocr"
    )
    assert r.status_code == 404


async def test_trigger_rejects_non_pdf(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shelf.api import processing as proc_api

    async def fake(_: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(proc_api.queue, "publish_ocr", fake)

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "n.txt", "content_type": "text/plain"},
        )
    ).json()["attachment"]
    await store_upload(att["id"])
    await client.post(f"/api/attachments/{att['id']}/complete")

    r = await client.post(f"/api/attachments/{att['id']}/processing/ocr")
    assert r.status_code == 400


async def test_processing_stats_counts_buckets(client: AsyncClient) -> None:
    """An attachment with no processing row counts as not_assessed; one
    with needs_ocr=true counts toward needs_ocr."""
    from datetime import UTC, datetime

    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    slug = await _login(client)
    await _make_pdf_attachment(client, slug)
    a2 = await _make_pdf_attachment(client, slug)

    # Seed only a2 with a processing row that flags needs_ocr.
    async with session_factory() as db:
        now = datetime.now(UTC)
        db.add(
            AttachmentProcessing(
                attachment_id=uuid.UUID(a2["id"]),
                assessed_at=now,
                page_count=1,
                text_chars=10,
                needs_ocr=True,
                needs_outline=False,
                ocr_status="untouched",
                outline_status="untouched",
            )
        )
        await db.commit()

    r = await client.get("/api/me/processing/stats")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total_pdfs"] == 2
    assert s["assessed"] == 1
    assert s["not_assessed"] == 1
    assert s["needs_ocr"] == 1
    assert s["needs_outline"] == 0
    # both rows are in "ocr_untouched" — a1 by virtue of the outer
    # join, a2 because we wrote 'untouched' explicitly.
    assert s["ocr_untouched"] == 2


async def test_processing_list_filter_needs_ocr(
    client: AsyncClient,
) -> None:
    from datetime import UTC, datetime

    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    slug = await _login(client)
    a1 = await _make_pdf_attachment(client, slug)
    a2 = await _make_pdf_attachment(client, slug)

    async with session_factory() as db:
        now = datetime.now(UTC)
        db.add(
            AttachmentProcessing(
                attachment_id=uuid.UUID(a2["id"]),
                assessed_at=now,
                page_count=10,
                needs_ocr=True,
                needs_outline=False,
            )
        )
        await db.commit()

    # bucket=needs_ocr returns only a2
    r = await client.get(
        "/api/me/processing/attachments", params={"bucket": "needs_ocr"}
    )
    assert r.status_code == 200, r.text
    rows = r.json()
    assert [row["id"] for row in rows] == [a2["id"]]

    # bucket=not_assessed returns only a1
    r = await client.get(
        "/api/me/processing/attachments", params={"bucket": "not_assessed"}
    )
    assert r.status_code == 200, r.text
    rows = r.json()
    assert [row["id"] for row in rows] == [a1["id"]]


async def test_processing_mutations_reject_trashed_item_and_accept_after_restore(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All five processing mutation endpoints return 404 for an attachment on a
    soft-deleted item without publishing jobs or mutating processing state, and
    work again once the item is restored."""
    from datetime import UTC, datetime

    import obstore
    from sqlalchemy import select

    from shelf.api import processing as proc_api
    from shelf.db import session_factory
    from shelf.models import Attachment, AttachmentDerivation, AttachmentProcessing

    published: list[tuple[str, uuid.UUID]] = []

    for job_kind in ("ocr", "ocr_gpu", "outline", "extract"):
        async def _capture(
            aid: uuid.UUID, *, _kind: str = job_kind
        ) -> bool:
            published.append((_kind, aid))
            return True

        monkeypatch.setattr(proc_api.queue, f"publish_{job_kind}", _capture)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug)
    att_id = uuid.UUID(att["id"])
    item_id = att["item_id"]

    # Seed running OCR + outline statuses, a removable derivation row, and a
    # legacy .original object so cancel and restore_original would otherwise
    # both perform visible mutations.
    async with session_factory() as db:
        att_row = await db.get(Attachment, att_id)
        assert att_row is not None
        derived_storage_key = storage.derived_key(att_row.storage_key, "ocr")
        original_storage_key = storage.original_key(att_row.storage_key)

        now = datetime.now(UTC)
        db.add(
            AttachmentProcessing(
                attachment_id=att_id,
                assessed_at=now,
                page_count=1,
                ocr_status="running",
                outline_status="running",
            )
        )
        db.add(
            AttachmentDerivation(
                attachment_id=att_id,
                kind="ocr",
                storage_key=derived_storage_key,
                parent_storage_key=att_row.storage_key,
                engine="test-ocr",
            )
        )
        await db.commit()

    store = storage.get_store()
    await obstore.put_async(store, derived_storage_key, b"%PDF-1.4 derived")
    await obstore.put_async(store, original_storage_key, b"%PDF-1.4 original")

    # Soft-delete the parent item.
    r = await client.delete(f"/api/items/{item_id}")
    assert r.status_code == 204, r.text
    published.clear()

    # Every processing mutation endpoint must reject the attachment with 404.
    for path, body in (
        (f"/api/attachments/{att_id}/processing/ocr", None),
        (f"/api/attachments/{att_id}/processing/ocr_gpu", None),
        (f"/api/attachments/{att_id}/processing/outline", None),
        (f"/api/attachments/{att_id}/processing/restore_original", None),
        (f"/api/attachments/{att_id}/processing/cancel", {"job": "ocr"}),
        (f"/api/attachments/{att_id}/processing/cancel", {"job": "outline"}),
    ):
        resp = await client.post(path, json=body)
        assert resp.status_code == 404, f"{path} ({body}) -> {resp.status_code}: {resp.text}"
        assert resp.json()["detail"] == "Attachment not found"

    assert published == []
    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, att_id)
        assert proc is not None
        assert proc.ocr_status == "running"
        assert proc.outline_status == "running"
        derivations = (
            await db.execute(
                select(AttachmentDerivation).where(
                    AttachmentDerivation.attachment_id == att_id
                )
            )
        ).scalars().all()
        assert len(derivations) == 1

    # Restoring the item makes the processing mutation routes accept it again.
    r = await client.post(f"/api/items/{item_id}/restore")
    assert r.status_code == 200, r.text

    r = await client.post(
        f"/api/attachments/{att_id}/processing/cancel", json={"job": "ocr"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["cancelled"] is True

    r = await client.post(f"/api/attachments/{att_id}/processing/ocr")
    assert r.status_code == 200, r.text
    assert published == [("ocr", att_id)]


async def test_processing_stats_and_list_exclude_trashed_items(
    client: AsyncClient,
) -> None:
    """Trashed items are excluded from both processing stats and listings,
    and reappear in both once restored from trash."""
    from datetime import UTC, datetime

    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug)
    att_id = uuid.UUID(att["id"])
    item_id = att["item_id"]

    async with session_factory() as db:
        db.add(
            AttachmentProcessing(
                attachment_id=att_id,
                assessed_at=datetime.now(UTC),
                page_count=1,
                needs_ocr=True,
                needs_outline=False,
                ocr_status="running",
                outline_status="untouched",
            )
        )
        await db.commit()

    # Before trashing: included in stats and across matching listing buckets.
    r = await client.get("/api/me/processing/stats")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total_pdfs"] == 1
    assert s["assessed"] == 1
    assert s["needs_ocr"] == 1
    assert s["ocr_running"] == 1

    for bucket in ("all", "needs_ocr", "ocr_running"):
        r = await client.get(
            "/api/me/processing/attachments", params={"bucket": bucket}
        )
        assert r.status_code == 200, r.text
        assert [row["id"] for row in r.json()] == [att["id"]]

    # Soft-delete the parent item: excluded from stats and all listing buckets.
    r = await client.delete(f"/api/items/{item_id}")
    assert r.status_code == 204, r.text

    r = await client.get("/api/me/processing/stats")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total_pdfs"] == 0
    assert s["assessed"] == 0
    assert s["needs_ocr"] == 0
    assert s["ocr_running"] == 0

    for bucket in ("all", "needs_ocr", "ocr_running"):
        r = await client.get(
            "/api/me/processing/attachments", params={"bucket": bucket}
        )
        assert r.status_code == 200, r.text
        assert r.json() == []

    # Restore from trash: reappears in stats and listing buckets.
    r = await client.post(f"/api/items/{item_id}/restore")
    assert r.status_code == 200, r.text

    r = await client.get("/api/me/processing/stats")
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total_pdfs"] == 1
    assert s["assessed"] == 1
    assert s["needs_ocr"] == 1
    assert s["ocr_running"] == 1

    for bucket in ("all", "needs_ocr", "ocr_running"):
        r = await client.get(
            "/api/me/processing/attachments", params={"bucket": bucket}
        )
        assert r.status_code == 200, r.text
        assert [row["id"] for row in r.json()] == [att["id"]]
