"""No stored object is left without a row that names it.

An object is written before its row, and rows are cascaded away by
deletes. Both have to hold up when the two run at the same time, and when
writing the row fails. Where nothing is known about whether a row was
written, the object stays.
"""

import asyncio
import io
import threading
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import fitz
import httpx
import obstore
import pytest
from httpx import ASGITransport, AsyncClient
from obstore.store import MemoryStore
from PIL import Image
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shelf.auth.tokens import mint
from shelf.db import engine, session_factory
from shelf.main import app
from shelf.models import (
    ApiToken,
    Attachment,
    AttachmentDerivation,
    AttachmentProcessing,
    Space,
)
from shelf.services import extraction, processing_state, queue, storage, uploads
from shelf.worker import _db_client, convert, extract, ocr, olmocr, outline
from shelf.worker._files import put_file

from .helpers import get_me, login, store_upload


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def presign(key: str, *_: object, **__: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", presign)
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def no_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    async def publish(_aid: uuid.UUID) -> bool:
        return True

    for kind in ("extract", "ocr", "ocr_gpu", "outline", "convert"):
        monkeypatch.setattr(queue, f"publish_{kind}", publish)


@pytest.fixture(autouse=True)
def sql_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_db_client, "_db", _db_client.SqlBackend())


@pytest.fixture(autouse=True)
def fake_engines(monkeypatch: pytest.MonkeyPatch) -> None:
    async def recognise(_aid: uuid.UUID, source: Any, target: Any = None) -> Any:
        if target is None:
            return _pdf()
        target.write_bytes(_pdf())
        return True

    monkeypatch.setattr(ocr, "_run_ocrmypdf_async", recognise)
    monkeypatch.setattr(olmocr, "_run_olmocr_async", recognise)


def _pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((20, 40), "1.1 A heading", fontsize=20)
    for line in range(6):
        page.insert_text((20, 80 + 20 * line), "body text of the page", fontsize=9)
    return bytes(doc.tobytes())


def _adds(db: AsyncSession, model: type) -> bool:
    return any(isinstance(o, model) for o in [*db.new, *db.identity_map.values()])


def _png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(out, "PNG")
    return out.getvalue()


async def _keys() -> set[str]:
    listed = await obstore.list(storage.get_store()).collect_async()
    return {meta["path"] for meta in listed}


async def _item(client: AsyncClient) -> str:
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": "T"}},
    )
    return str(r.json()["id"])


async def _attachment(
    client: AsyncClient, item_id: str, *, image: bool = False
) -> uuid.UUID:
    filename, content_type = (
        ("a.png", "image/png") if image else ("a.pdf", "application/pdf")
    )
    r = await client.post(
        f"/api/items/{item_id}/attachments",
        json={"filename": filename, "content_type": content_type},
    )
    aid = r.json()["attachment"]["id"]
    await store_upload(aid, _png() if image else _pdf())
    assert (await client.post(f"/api/attachments/{aid}/complete")).status_code == 200
    return uuid.UUID(aid)


async def _worker_job(client: AsyncClient, kind: str) -> uuid.UUID:
    await login(client, "a@example.com")
    return await _attachment(client, await _item(client), image=kind == "convert")


RUN: dict[str, Callable[[uuid.UUID], Awaitable[None]]] = {
    "convert": convert.convert_attachment,
    "ocr": ocr.ocr_attachment,
    "ocr_gpu": olmocr.olmocr_attachment,
    "outline": outline.outline_attachment,
}


async def _token(scope: str) -> str:
    minted = mint()
    async with session_factory() as db:
        owner = (await db.execute(select(Space.owner_id))).scalars().first()
        db.add(
            ApiToken(
                user_id=owner,
                name=scope,
                token_hash=minted.token_hash,
                prefix=minted.prefix,
                scopes=[scope],
            )
        )
        await db.commit()
    return minted.plaintext


async def _use_worker_api(monkeypatch: pytest.MonkeyPatch) -> None:
    token = await _token("worker")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_: real_client(transport=ASGITransport(app=app), base_url="http://test"),
    )
    monkeypatch.setattr(_db_client, "_db", _db_client.HttpBackend("http://test", token))


# ── a job whose row can't be written ──────────────────────────────────────


@pytest.mark.parametrize("backend", ["sql", "api"])
@pytest.mark.parametrize("kind", list(RUN))
async def test_attachment_deleted_while_a_result_is_stored(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: str, backend: str
) -> None:
    aid = await _worker_job(client, kind)
    # Kept for the job's token to have an owner, and to see that it stays.
    if backend == "api":
        await _use_worker_api(monkeypatch)
    db = _db_client.get_db()
    real = db.insert_derivation

    async def delete_first(*args: Any, **kwargs: Any) -> Any:
        # As the delete path does it, for the keys that have a row by now.
        async with session_factory() as s:
            att = await s.get(Attachment, aid)
            assert att is not None
            async with storage.delete_attachment_blobs(s, [aid]):
                await s.delete(att)
                await s.commit()
        return await real(*args, **kwargs)

    monkeypatch.setattr(db, "insert_derivation", delete_first)
    await RUN[kind](aid)

    assert await _keys() == set()


@pytest.mark.parametrize("kind", list(RUN))
async def test_a_row_that_fails_to_be_written_takes_its_object_along(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    aid = await _worker_job(client, kind)
    before = await _keys()

    async def fail(*_: object) -> bool:
        raise RuntimeError("database down")

    monkeypatch.setattr(processing_state, "may_store_copy", fail)
    with pytest.raises(RuntimeError, match="database down"):
        await RUN[kind](aid)

    assert await _keys() == before


@pytest.mark.parametrize("kind", list(RUN))
async def test_a_commit_that_may_have_gone_through_keeps_the_object(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    aid = await _worker_job(client, kind)
    commit = AsyncSession.commit

    async def commit_then_lose_the_answer(self: AsyncSession) -> None:
        adds = _adds(self, AttachmentDerivation)
        await commit(self)
        if adds:
            raise OSError("connection lost")

    monkeypatch.setattr(AsyncSession, "commit", commit_then_lose_the_answer)
    with pytest.raises(OSError, match="connection lost"):
        await RUN[kind](aid)

    async with session_factory() as db:
        key = await db.scalar(select(AttachmentDerivation.storage_key))
    assert key in await _keys()


@pytest.mark.parametrize(
    ("answer", "attachment", "kept"),
    [
        (httpx.ConnectError, "there", False),
        (httpx.ReadTimeout, "there", True),
        (httpx.ReadTimeout, "gone", False),
        (httpx.ReadTimeout, "unknown", True),
        (400, "there", False),
        (404, "gone", False),
        (409, "there", False),
        (500, "there", True),
        (502, "gone", False),
    ],
)
async def test_what_the_worker_api_answers_decides_about_the_object(
    monkeypatch: pytest.MonkeyPatch, answer: Any, attachment: str, kept: bool
) -> None:
    aid = uuid.uuid4()
    await obstore.put_async(storage.get_store(), "k", b"x")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            if isinstance(answer, int):
                return httpx.Response(answer)
            raise answer("no answer", request=request)
        if attachment == "unknown":
            raise httpx.ConnectError("down", request=request)
        if attachment == "gone":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": str(aid),
                "item_id": str(uuid.uuid4()),
                "storage_key": "a",
                "filename": "a.pdf",
                "content_type": "application/pdf",
                "size_bytes": 1,
                "uploaded_at": None,
            },
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_: real_client(transport=httpx.MockTransport(handle))
    )
    backend = _db_client.HttpBackend("http://test", "token")

    if answer in (404, 409):
        assert await backend.insert_derivation(aid, "ocr", "k", "a", "e") is None
    else:
        with pytest.raises(httpx.HTTPError):
            await backend.insert_derivation(aid, "ocr", "k", "a", "e")

    assert ("k" in await _keys()) is kept


# ── an upload whose row can't be written ──────────────────────────────────


async def _upload(client: AsyncClient, item_id: str, token: str) -> httpx.Response:
    return await client.post(
        "/api/v1/upload",
        headers={"Authorization": f"Bearer {token}"},
        files={"file": ("a.pdf", b"%PDF-1.4", "application/pdf")},
        data={"item_id": item_id},
    )


@pytest.mark.parametrize(
    ("failure", "kept"),
    [("before", False), ("refused", False), ("lost", True)],
)
async def test_failed_upload(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, failure: str, kept: bool
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    token = await _token("upload")
    commit = AsyncSession.commit

    async def fail_early(*_: object) -> list[Any]:
        raise OSError("failed")

    async def fail_commit(self: AsyncSession) -> None:
        if not _adds(self, Attachment):
            await commit(self)
        elif failure == "refused":
            raise IntegrityError("COMMIT", {}, Exception("refused"))
        else:
            await commit(self)
            raise OSError("failed")

    if failure == "before":
        monkeypatch.setattr(extraction, "mark_for_processing", fail_early)
    else:
        monkeypatch.setattr(AsyncSession, "commit", fail_commit)

    with pytest.raises((OSError, IntegrityError)):
        await _upload(client, item_id, token)

    assert bool(await _keys()) is kept


# ── deletes that run at the same time ─────────────────────────────────────


async def _until_blocked(task: "asyncio.Task[Any]") -> None:
    """Until the task is done or a statement waits for a lock."""
    async with engine.connect() as conn:
        for _ in range(200):
            waiting = await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
            await conn.rollback()  # a new look at the activity each time
            if waiting or task.done():
                return
            await asyncio.sleep(0.05)
    raise AssertionError("neither blocked nor done")


async def _delete(client: AsyncClient, what: str, item_id: str, aid: uuid.UUID) -> None:
    if what == "attachment":
        r = await client.delete(f"/api/attachments/{aid}")
    else:
        assert (await client.delete(f"/api/items/{item_id}")).status_code == 204
        r = await client.delete(f"/api/items/{item_id}", params={"permanent": "true"})
    assert r.status_code == 204, r.text


@pytest.mark.parametrize("processing_row", [True, False])
@pytest.mark.parametrize("what", ["attachment", "item"])
async def test_delete_waits_for_a_result_being_added(
    client: AsyncClient, what: str, processing_row: bool
) -> None:
    """A worker is between its check and its commit when the delete comes.
    With a processing row it holds that row's lock and has yet to insert."""
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        live = att.storage_key
        row = await db.get(AttachmentProcessing, aid)
        if processing_row and row is None:
            db.add(AttachmentProcessing(attachment_id=aid))
        elif not processing_row and row is not None:
            await db.delete(row)
        await db.commit()
    key = storage.derived_key(live, "ocr")
    await obstore.put_async(storage.get_store(), key, b"x")

    async with session_factory() as worker:
        assert await processing_state.may_store_copy(worker, aid, "ocr", live)
        copy = AttachmentDerivation(
            attachment_id=aid,
            kind="ocr",
            storage_key=key,
            parent_storage_key=live,
            engine="test",
        )
        if not processing_row:
            worker.add(copy)
            await worker.flush()
        deleting = asyncio.create_task(_delete(client, what, item_id, aid))
        await _until_blocked(deleting)
        if processing_row:
            worker.add(copy)
        await worker.commit()
    await deleting

    assert await _keys() == set()


def _hold_delete(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop a delete once it knows the keys, before it removes the rows."""
    listed, go_on = asyncio.Event(), asyncio.Event()
    real = storage.attachment_blob_keys

    async def list_then_wait(*args: Any) -> list[str]:
        keys = await real(*args)
        listed.set()
        await go_on.wait()
        return keys

    monkeypatch.setattr(storage, "attachment_blob_keys", list_then_wait)
    return listed, go_on


async def test_no_result_is_added_while_a_delete_runs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    listed, go_on = _hold_delete(monkeypatch)

    deleting = asyncio.create_task(_delete(client, "attachment", item_id, aid))
    await asyncio.wait_for(listed.wait(), 10)
    running = asyncio.create_task(ocr.ocr_attachment(aid))
    await _until_blocked(running)
    go_on.set()
    await deleting
    # Its status writes find no attachment any more.
    await asyncio.gather(running, return_exceptions=True)

    assert await _keys() == set()


async def test_extraction_and_a_delete_do_not_deadlock(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    await extract.extract_attachment(aid)  # there are pages to replace
    listed, go_on = _hold_delete(monkeypatch)

    deleting = asyncio.create_task(_delete(client, "attachment", item_id, aid))
    await asyncio.wait_for(listed.wait(), 10)
    extracting = asyncio.create_task(extract.extract_attachment(aid))
    await _until_blocked(extracting)
    go_on.set()

    await deleting
    with pytest.raises(LookupError):
        await extracting


async def test_no_upload_slips_into_an_item_being_deleted(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    token = await _token("upload")
    listed, go_on = _hold_delete(monkeypatch)
    # An upload that found the item before it was trashed, and is storing.
    storing, store_on = asyncio.Event(), asyncio.Event()
    put = obstore.put_async

    async def put_later(*args: Any, **kwargs: Any) -> Any:
        storing.set()
        await store_on.wait()
        return await put(*args, **kwargs)

    monkeypatch.setattr(obstore, "put_async", put_later)
    uploading = asyncio.create_task(_upload(client, item_id, token))
    await asyncio.wait_for(storing.wait(), 10)

    deleting = asyncio.create_task(_delete(client, "item", item_id, aid))
    await asyncio.wait_for(listed.wait(), 10)
    store_on.set()
    await _until_blocked(uploading)
    go_on.set()
    await deleting
    await asyncio.gather(uploading, return_exceptions=True)

    assert await _keys() == set()


# ── a processing row that appears during a delete ─────────────────────────


@pytest.mark.parametrize("backend", ["sql", "api"])
@pytest.mark.parametrize("what", ["attachment", "item"])
async def test_a_first_processing_row_during_a_delete(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, what: str, backend: str
) -> None:
    """A delete is about to lock the attachment for good. The first
    processing row is added, and a worker is between its check and its row."""
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    async with session_factory() as db:
        await db.execute(
            delete(AttachmentProcessing).where(AttachmentProcessing.attachment_id == aid)
        )
        await db.commit()
        att = await db.get(Attachment, aid)
        assert att is not None
        live = att.storage_key
    key = storage.derived_key(live, "ocr")
    await obstore.put_async(storage.get_store(), key, b"x")
    if backend == "api":
        await _use_worker_api(monkeypatch)

    locking, lock = asyncio.Event(), asyncio.Event()
    execute = AsyncSession.execute

    async def hold_the_full_lock(self: Any, statement: Any, *args: Any, **kwargs: Any) -> Any:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        if "FROM attachments" in sql and sql.endswith("FOR UPDATE") and not locking.is_set():
            locking.set()
            await lock.wait()
        return await execute(self, statement, *args, **kwargs)

    checked, add = asyncio.Event(), asyncio.Event()
    may_store = processing_state.may_store_copy

    async def check_then_wait(*args: Any) -> bool:
        allowed = await may_store(*args)
        checked.set()
        await add.wait()
        return allowed

    monkeypatch.setattr(AsyncSession, "execute", hold_the_full_lock)
    monkeypatch.setattr(processing_state, "may_store_copy", check_then_wait)

    deleting = asyncio.create_task(_delete(client, what, item_id, aid))
    await asyncio.wait_for(locking.wait(), 10)
    await asyncio.wait_for(
        _db_client.SqlBackend().upsert_processing(aid, {"ocr_status": "running"}), 10
    )
    adding = asyncio.create_task(
        _db_client.get_db().insert_derivation(aid, "ocr", key, live, "test")
    )
    await asyncio.wait_for(checked.wait(), 10)
    lock.set()
    await _until_blocked(deleting)
    add.set()

    await asyncio.wait_for(asyncio.gather(deleting, adding), 20)
    assert await _keys() == set()


async def test_extraction_and_an_item_delete_do_not_deadlock(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extraction of a file without a hash, holding the attachment when the
    delete locks the item."""
    await login(client, "a@example.com")
    item_id = await _item(client)
    aid = await _attachment(client, item_id)
    async with session_factory() as db:
        await db.execute(update(Attachment).where(Attachment.id == aid).values(sha256=None))
        await db.commit()
    # Pause where the text is being assessed: after the first statement that
    # writes the attachment row, before the last.
    holding, go_on = threading.Event(), threading.Event()
    assess = extract.assess_text_quality

    def wait_then_assess(*args: Any) -> Any:
        holding.set()
        go_on.wait(20)
        return assess(*args)

    monkeypatch.setattr(extract, "assess_text_quality", wait_then_assess)
    extracting = asyncio.create_task(extract.extract_attachment(aid))
    assert await asyncio.to_thread(holding.wait, 10)
    deleting = asyncio.create_task(_delete(client, "item", item_id, aid))
    await _until_blocked(deleting)
    go_on.set()

    await asyncio.wait_for(asyncio.gather(extracting, deleting), 20)
    assert await _keys() == set()


# ── clean-up that must happen whatever else fails ─────────────────────────


async def test_failed_upload_on_a_lost_connection(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    token = await _token("upload")
    put = obstore.put_async

    async def put_then_fail(*args: Any, **kwargs: Any) -> Any:
        await put(*args, **kwargs)
        raise OSError("upload failed")

    async def no_rollback(_self: AsyncSession) -> None:
        raise OSError("connection lost")

    monkeypatch.setattr(obstore, "put_async", put_then_fail)
    monkeypatch.setattr(AsyncSession, "rollback", no_rollback)
    with pytest.raises(OSError, match="upload failed"):
        await _upload(client, item_id, token)

    assert await _keys() == set()


async def _cancel_at(
    monkeypatch: pytest.MonkeyPatch,
    owner: Any,
    name: str,
    work: Callable[[], Awaitable[Any]],
) -> None:
    """Run ``work`` and cancel it once ``owner.name`` has done its part,
    before the caller hears of it."""
    reached = asyncio.Event()
    real = getattr(owner, name)

    async def hang(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(owner, name, hang)
    task = asyncio.ensure_future(work())
    await asyncio.wait_for(reached.wait(), 10)
    monkeypatch.setattr(owner, name, real)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancelled_upload(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    item_id = await _item(client)
    async with session_factory() as db:
        await _cancel_at(monkeypatch, obstore, "put_async", lambda: _store_upload(db, item_id))

    assert await _keys() == set()


async def _store_upload(db: AsyncSession, item_id: str) -> None:
    async with uploads.stored_for_new_row(
        db, "k", b"x", existing_item_id=uuid.UUID(item_id)
    ):
        pass


async def test_cancelled_put(monkeypatch: pytest.MonkeyPatch) -> None:
    await _cancel_at(monkeypatch, obstore, "put_async", lambda: put_file("k", b"x"))
    assert await _keys() == set()


async def test_cancelled_before_the_row_is_committed(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _worker_job(client, "ocr")
    before = await _keys()
    await _cancel_at(
        monkeypatch, processing_state, "may_store_copy", lambda: ocr.ocr_attachment(aid)
    )
    assert await _keys() == before


async def test_cancelled_request_to_the_worker_api(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "a@example.com")
    aid = uuid.uuid4()  # the attachment is gone
    await _item(client)
    real = httpx.AsyncClient
    await _use_worker_api(monkeypatch)
    await obstore.put_async(storage.get_store(), "k", b"x")
    backend = _db_client.get_db()
    reached = asyncio.Event()

    class Hanging(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(404)
            reached.set()
            await asyncio.Event().wait()
            raise AssertionError

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: real(transport=Hanging()))
    task = asyncio.create_task(backend.insert_derivation(aid, "ocr", "k", "a", "e"))
    await asyncio.wait_for(reached.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _keys() == set()


async def test_cancelled_outline_before_its_row(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    aid = await _worker_job(client, "outline")
    before = await _keys()
    real = outline._superseded

    async def hang_once_stored(*args: Any) -> bool:
        if await _keys() != before:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)
        return await real(*args)

    monkeypatch.setattr(outline, "_superseded", hang_once_stored)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(outline.outline_attachment(aid))

    assert await _keys() == before
