"""Completing uploads and sweeping pending ones: both ask storage whether
the object is there, and tell "missing" from "no answer"."""

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import obstore
import pytest
from httpx import AsyncClient
from obstore.exceptions import GenericError, NotFoundError
from obstore.store import MemoryStore
from sqlalchemy import select, update

from shelf.api import me
from shelf.db import session_factory
from shelf.models import Attachment, AttachmentProcessing, AuditEvent
from shelf.services import queue, storage

from .helpers import get_me, login, store_upload

BODY = b"%PDF-1.4\nsome bytes\n%%EOF\n"
SWEEP = "/api/me/attachments/cleanup-orphans"


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def fake_presign(key: str, *_: object, **__: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def extracts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Published extract jobs, and whether the row was committed by then."""
    sent: list[tuple[str, bool]] = []

    async def fake(aid: uuid.UUID) -> bool:
        row = await _row(str(aid))
        sent.append((str(aid), row is not None and row.uploaded_at is not None))
        return True

    monkeypatch.setattr(queue, "publish_extract", fake)
    return sent


async def _row(aid: str) -> Attachment | None:
    async with session_factory() as db:
        return await db.get(Attachment, uuid.UUID(aid))


async def _stored() -> list[str]:
    listed = await obstore.list(storage.get_store()).collect_async()
    return [meta["path"] for meta in listed]


async def _uploads_logged(aid: str) -> list[AuditEvent]:
    async with session_factory() as db:
        return list(
            (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.action == "attachment.upload",
                        AuditEvent.target_id == uuid.UUID(aid),
                    )
                )
            ).scalars()
        )


async def _register(client: AsyncClient, *, old: bool = False) -> str:
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    r = await client.post(
        f"/api/items/{item['id']}/attachments",
        json={"filename": "a.pdf", "content_type": "application/pdf", "size_bytes": 1},
    )
    aid = str(r.json()["attachment"]["id"])
    if old:
        async with session_factory() as db:
            await db.execute(
                update(Attachment)
                .where(Attachment.id == uuid.UUID(aid))
                .values(created_at=datetime.now(UTC) - timedelta(hours=2))
            )
            await db.commit()
    return aid


def _fail_lookups(
    monkeypatch: pytest.MonkeyPatch, error: Exception, key: str | None = None
) -> list[str]:
    """Make HEAD requests fail (all, or only for `key`); returns the keys asked."""
    asked: list[str] = []
    real = storage.head_object

    async def head(k: str) -> dict[str, object]:
        asked.append(k)
        if key is None or k == key:
            raise error
        return await real(k)

    monkeypatch.setattr(storage, "head_object", head)
    return asked


@pytest.fixture(params=["web", "token"])
async def complete(request: pytest.FixtureRequest, client: AsyncClient) -> Any:
    """Calls one of the two /complete routes."""
    await login(client, "a@example.com")
    if request.param == "web":
        return lambda aid: client.post(f"/api/attachments/{aid}/complete")
    r = await client.post("/api/me/tokens", json={"name": "t", "scopes": ["upload"]})
    headers = {"Authorization": f"Bearer {r.json()['plaintext']}"}
    return lambda aid, query="": client.post(
        f"/api/v1/uploads/{aid}/complete{query}", headers=headers
    )


# ── /complete ────────────────────────────────────────────────────────────


async def test_complete_stores_the_size_storage_reports(
    client: AsyncClient, complete: Any, extracts: list[tuple[str, bool]]
) -> None:
    aid = await _register(client)
    await store_upload(aid, BODY)
    r = await complete(aid)
    assert r.status_code == 200, r.text
    assert r.json()["size_bytes"] == len(BODY)
    row = await _row(aid)
    assert row is not None and row.size_bytes == len(BODY)
    [event] = await _uploads_logged(aid)
    assert event.details is not None and event.details["size_bytes"] == len(BODY)
    assert extracts == [(aid, True)]


async def test_complete_refuses_a_missing_object(
    client: AsyncClient, complete: Any, extracts: list[tuple[str, bool]]
) -> None:
    aid = await _register(client)
    r = await complete(aid)
    assert r.status_code == 409, r.text
    row = await _row(aid)
    assert row is not None
    assert (row.uploaded_at, row.size_bytes, row.extraction_status) == (None, 1, None)
    assert await _uploads_logged(aid) == []
    assert extracts == []


async def test_complete_answers_503_when_storage_gives_no_answer(
    client: AsyncClient, complete: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _register(client)
    await store_upload(aid)
    with monkeypatch.context() as m:
        _fail_lookups(m, GenericError("connection refused"))
        assert (await complete(aid)).status_code == 503
    row = await _row(aid)
    assert row is not None and row.uploaded_at is None
    # Nothing is lost: the same call works once storage is back.
    assert (await complete(aid)).status_code == 200


async def test_completing_twice_does_not_ask_storage(
    client: AsyncClient, complete: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _register(client)
    await store_upload(aid)
    first = (await complete(aid)).json()
    asked = _fail_lookups(monkeypatch, GenericError("down"))
    again = await complete(aid)
    assert again.status_code == 200
    assert again.json()["uploaded_at"] == first["uploaded_at"]
    assert asked == []


async def test_concurrent_completes_finish_once(
    client: AsyncClient, complete: Any, extracts: list[tuple[str, bool]]
) -> None:
    aid = await _register(client)
    await store_upload(aid)
    answers = await asyncio.gather(*(complete(aid) for _ in range(4)))
    assert [r.status_code for r in answers] == [200] * 4
    assert len(await _uploads_logged(aid)) == 1
    assert extracts == [(aid, True)]


@pytest.mark.parametrize("complete", ["token"], indirect=True)
async def test_verify_checks_a_completed_upload_too(
    client: AsyncClient, complete: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _register(client)
    key = await store_upload(aid)
    assert (await complete(aid)).status_code == 200
    assert (await complete(aid, "?verify=true")).status_code == 200
    with monkeypatch.context() as m:
        _fail_lookups(m, GenericError("down"))
        assert (await complete(aid, "?verify=true")).status_code == 503
    await storage.delete_object(key)
    assert (await complete(aid, "?verify=true")).status_code == 409


# ── stored_size ──────────────────────────────────────────────────────────


async def test_stored_size_tells_missing_from_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await storage.stored_size("nothing/here") is None
    with monkeypatch.context() as m:
        _fail_lookups(m, NotFoundError("404"))
        assert await storage.stored_size("k") is None
    with monkeypatch.context() as m:
        _fail_lookups(m, GenericError("500"))
        with pytest.raises(storage.StorageUnavailableError):
            await storage.stored_size("k")

    async def hang(_key: str) -> dict[str, object]:
        await asyncio.sleep(60)
        return {}

    monkeypatch.setattr(storage, "head_object", hang)
    monkeypatch.setattr(storage, "LOOKUP_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(storage.StorageUnavailableError):
        await storage.stored_size("k")


async def test_a_web_upload_stores_one_object(client: AsyncClient) -> None:
    await login(client, "a@example.com")
    aid = await _register(client)
    key = await store_upload(aid, BODY)
    assert (await client.post(f"/api/attachments/{aid}/complete")).status_code == 200
    assert await _stored() == [key]


# ── clean-up ─────────────────────────────────────────────────────────────


async def test_sweep_finishes_an_upload_whose_object_is_there(
    client: AsyncClient, extracts: list[tuple[str, bool]]
) -> None:
    await login(client, "a@example.com")
    aid = await _register(client, old=True)
    key = await store_upload(aid, BODY)
    r = await client.post(SWEEP)
    assert r.json() == {"deleted": 0, "finished": 1}
    row = await _row(aid)
    assert row is not None and row.uploaded_at is not None
    # Whole, although the registered size was another.
    assert row.size_bytes == len(BODY)
    assert row.extraction_status == "pending"
    assert await _stored() == [key]
    async with session_factory() as db:
        assert await db.get(AttachmentProcessing, row.id) is None
    assert len(await _uploads_logged(aid)) == 1
    assert extracts == [(aid, True)]
    assert (await client.post(SWEEP)).json() == {"deleted": 0, "finished": 0}


async def test_sweep_deletes_only_rows_whose_object_is_missing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    missing = await _register(client, old=True)
    unknown = await _register(client, old=True)
    recent = await _register(client)
    key = await store_upload(unknown)
    _fail_lookups(monkeypatch, GenericError("down"), key)
    r = await client.post(SWEEP)
    assert r.json() == {"deleted": 1, "finished": 0}
    assert await _row(missing) is None
    for aid in (unknown, recent):
        row = await _row(aid)
        assert row is not None and row.uploaded_at is None
    monkeypatch.undo()
    assert await _stored() == [key]


@pytest.mark.parametrize("stored", [True, False])
@pytest.mark.parametrize("change", ["completed", "deleted"])
async def test_sweep_leaves_a_row_that_changed_since_the_query(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    extracts: list[tuple[str, bool]],
    stored: bool,
    change: str,
) -> None:
    """The change lands while storage is being asked."""
    await login(client, "a@example.com")
    aid = await _register(client, old=True)
    key = await store_upload(aid)
    real = storage.stored_size

    async def changed_meanwhile(k: str) -> int | None:
        monkeypatch.setattr(storage, "stored_size", real)
        if change == "completed":
            r = await client.post(f"/api/attachments/{aid}/complete")
            assert r.status_code == 200
        else:
            r = await client.delete(f"/api/attachments/{aid}")
            assert r.status_code == 204
        return len(BODY) if stored else None

    monkeypatch.setattr(storage, "stored_size", changed_meanwhile)
    r = await client.post(SWEEP)
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": 0, "finished": 0}
    done = change == "completed"
    assert (await _row(aid) is not None) is done
    assert (key in await _stored()) is done
    assert len(await _uploads_logged(aid)) == int(done)
    assert len(extracts) == int(done)


async def test_sweep_limits_concurrent_lookups(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    for _ in range(5):
        await _register(client, old=True)
    running = peak = 0

    async def slow(_key: str) -> int | None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return None

    monkeypatch.setattr(storage, "stored_size", slow)
    monkeypatch.setattr(me, "_CLEANUP_LOOKUPS", 2)
    assert (await client.post(SWEEP)).json()["deleted"] == 5
    assert peak == 2
