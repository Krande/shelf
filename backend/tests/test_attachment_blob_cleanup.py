"""Deleting attachment rows deletes the objects they own.

An attachment owns its live blob, a ``.original`` snapshot and one object
per derivation. The rows cascade in Postgres; the objects have to be
removed explicitly, and only once the rows are really gone.
"""

import logging
import uuid
from collections.abc import Iterator

import obstore
import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore
from sqlalchemy.ext.asyncio import AsyncSession

from shelf.db import session_factory
from shelf.models import Attachment, AttachmentDerivation
from shelf.services import storage

from .helpers import get_me, login


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[MemoryStore]:
    store = MemoryStore()
    storage._store = store

    async def fake_presign(key: str, **_: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    monkeypatch.setattr(storage, "presign_download", fake_presign)
    yield store
    storage.reset_store()


async def _keys(store: MemoryStore) -> set[str]:
    return {meta["path"] for meta in await obstore.list(store).collect_async()}


async def _item_with_blobs(client: AsyncClient, title: str) -> tuple[str, list[str]]:
    """An item whose one attachment has a live blob, an original and a
    derivation, all present in the store. Returns the item id and keys."""
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": title}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "a.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(att["id"]))
        assert row is not None
        live = row.storage_key
        derived = storage.derived_key(live, "ocr")
        db.add(
            AttachmentDerivation(
                attachment_id=row.id,
                kind="ocr",
                storage_key=derived,
                parent_storage_key=live,
                engine="ocr/test",
            )
        )
        await db.commit()
    keys = [live, storage.original_key(live), derived]
    for key in keys:
        await obstore.put_async(storage.get_store(), key, b"%PDF-1.7")
    return item["id"], keys


async def _trash(client: AsyncClient, item_id: str) -> None:
    r = await client.delete(f"/api/items/{item_id}")
    assert r.status_code == 204, r.text


async def test_permanent_item_delete_removes_every_attachment_object(
    client: AsyncClient, memory_store: MemoryStore
) -> None:
    await login(client, "a@example.com")
    item_id, keys = await _item_with_blobs(client, "gone")
    _, kept = await _item_with_blobs(client, "kept")
    await _trash(client, item_id)

    r = await client.delete(f"/api/items/{item_id}", params={"permanent": "true"})
    assert r.status_code == 204, r.text

    remaining = await _keys(memory_store)
    assert remaining.isdisjoint(keys)
    assert set(kept) <= remaining


async def test_trashing_an_item_keeps_its_objects(
    client: AsyncClient, memory_store: MemoryStore
) -> None:
    await login(client, "a@example.com")
    item_id, keys = await _item_with_blobs(client, "trashed")
    await _trash(client, item_id)
    assert set(keys) <= await _keys(memory_store)


async def test_failed_commit_deletes_no_object(
    client: AsyncClient, memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id, keys = await _item_with_blobs(client, "stays")
    await _trash(client, item_id)

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await client.delete(f"/api/items/{item_id}", params={"permanent": "true"})
    monkeypatch.undo()

    assert set(keys) <= await _keys(memory_store)
    async with session_factory() as db:
        live = await db.get(Attachment, uuid.UUID(keys[0].rsplit("/", 1)[1]))
        assert live is not None


async def test_attachment_delete_removes_its_objects(
    client: AsyncClient, memory_store: MemoryStore
) -> None:
    await login(client, "a@example.com")
    _, keys = await _item_with_blobs(client, "doc")
    att_id = keys[0].rsplit("/", 1)[1]

    r = await client.delete(f"/api/attachments/{att_id}")
    assert r.status_code == 204, r.text
    assert (await _keys(memory_store)).isdisjoint(keys)


async def test_object_delete_failure_is_logged_and_the_rest_still_go(
    client: AsyncClient,
    memory_store: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await login(client, "a@example.com")
    item_id, keys = await _item_with_blobs(client, "partial")
    await _trash(client, item_id)
    stuck = keys[1]
    real_delete = storage.delete_object

    async def flaky_delete(key: str) -> None:
        if key == stuck:
            raise OSError("store unavailable")
        await real_delete(key)

    monkeypatch.setattr(storage, "delete_object", flaky_delete)
    with caplog.at_level(logging.WARNING, logger=storage.log.name):
        r = await client.delete(
            f"/api/items/{item_id}", params={"permanent": "true"}
        )
    assert r.status_code == 204, r.text

    assert (await _keys(memory_store)) & set(keys) == {stuck}
    assert any(stuck in rec.getMessage() for rec in caplog.records)
