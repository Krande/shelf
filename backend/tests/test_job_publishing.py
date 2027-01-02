"""Jobs are published only once the row they point at is committed, and
publishing can neither raise nor lose a job a worker sees too early."""

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient
from obstore.store import MemoryStore
from sqlalchemy.ext.asyncio import AsyncSession

from shelf import main
from shelf.config import settings
from shelf.db import session_factory
from shelf.models import Attachment
from shelf.services import queue, storage
from shelf.worker import extract as extract_mod

from .helpers import login, store_upload

PDF = b"%PDF-1.4\n%%EOF\n"


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def fake_presign(key: str, *_: object, **__: object) -> str:
        return f"https://memory/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def fresh_queue_state() -> Iterator[None]:
    queue._nc = None
    queue._js = None
    queue._last_connect_failure = None
    yield
    queue._nc = None
    queue._js = None
    queue._last_connect_failure = None


@pytest.fixture
def seen_at_publish(monkeypatch: pytest.MonkeyPatch) -> list[tuple[uuid.UUID, bool]]:
    """Each published extract job, with whether a separate session could
    already see the row as uploaded at the moment of publishing."""
    seen: list[tuple[uuid.UUID, bool]] = []

    async def fake_publish(aid: uuid.UUID) -> bool:
        async with session_factory() as db:
            row = await db.get(Attachment, aid)
            seen.append((aid, row is not None and row.uploaded_at is not None))
        return True

    monkeypatch.setattr(queue, "publish_extract", fake_publish)
    return seen


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _token(client: AsyncClient) -> str:
    r = await client.post("/api/me/tokens", json={"name": "t", "scopes": ["upload", "search"]})
    assert r.status_code == 201, r.text
    return str(r.json()["plaintext"])


async def _registered_pdf(client: AsyncClient) -> str:
    """A web-registered PDF attachment that hasn't been completed."""
    me = (await client.get("/api/me")).json()
    slug = f"u-{me['id'].replace('-', '')[:8]}"
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "a.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    return str(att["id"])


# ── publish after commit ─────────────────────────────────────────────────


async def test_web_complete_publishes_after_commit(
    client: AsyncClient, seen_at_publish: list[tuple[uuid.UUID, bool]]
) -> None:
    await login(client, "a@example.com")
    aid = await _registered_pdf(client)
    await store_upload(aid)
    r = await client.post(f"/api/attachments/{aid}/complete")
    assert r.status_code == 200, r.text
    assert seen_at_publish == [(uuid.UUID(aid), True)]


async def test_token_inline_upload_publishes_after_commit(
    client: AsyncClient, seen_at_publish: list[tuple[uuid.UUID, bool]]
) -> None:
    await login(client, "a@example.com")
    token = await _token(client)
    r = await client.post(
        "/api/v1/upload",
        headers=_auth(token),
        files={"file": ("a.pdf", PDF, "application/pdf")},
        data={"title": "T"},
    )
    assert r.status_code == 201, r.text
    aid = uuid.UUID(r.json()["attachment"]["id"])
    assert seen_at_publish == [(aid, True)]


async def test_token_complete_publishes_after_commit(
    client: AsyncClient, seen_at_publish: list[tuple[uuid.UUID, bool]]
) -> None:
    await login(client, "a@example.com")
    token = await _token(client)
    r = await client.post(
        "/api/v1/uploads/register",
        headers=_auth(token),
        json={"filename": "a.pdf", "content_type": "application/pdf", "title": "T"},
    )
    assert r.status_code == 201, r.text
    aid = uuid.UUID(r.json()["attachment"]["id"])
    await store_upload(aid)
    r = await client.post(f"/api/v1/uploads/{aid}/complete", headers=_auth(token))
    assert r.status_code == 200, r.text
    assert seen_at_publish == [(aid, True)]


async def test_nothing_is_published_when_the_commit_fails(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    seen_at_publish: list[tuple[uuid.UUID, bool]],
) -> None:
    await login(client, "a@example.com")
    aid = await _registered_pdf(client)

    await store_upload(aid)

    async def failing_commit(self: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(AsyncSession, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await client.post(f"/api/attachments/{aid}/complete")
    monkeypatch.undo()

    assert seen_at_publish == []
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(aid))
        assert row is not None and row.uploaded_at is None


# ── extract: an unseen row is retried, not acked ─────────────────────────


async def test_extract_raises_for_a_missing_row(client: AsyncClient) -> None:
    with pytest.raises(LookupError):
        await extract_mod.extract_attachment(uuid.uuid4())


async def test_extract_raises_for_a_row_not_uploaded_yet(
    client: AsyncClient,
) -> None:
    await login(client, "a@example.com")
    aid = await _registered_pdf(client)
    with pytest.raises(LookupError):
        await extract_mod.extract_attachment(aid)


# ── publishing never raises ──────────────────────────────────────────────


def _unreachable(monkeypatch: pytest.MonkeyPatch, connect: object) -> list[int]:
    import nats

    calls: list[int] = []

    async def counted(*args: object, **kwargs: object) -> object:
        calls.append(1)
        return await connect()  # type: ignore[operator]

    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:1")
    monkeypatch.setattr(nats, "connect", counted)
    return calls


async def test_publish_returns_false_when_connect_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse() -> None:
        raise OSError("connection refused")

    calls = _unreachable(monkeypatch, refuse)
    assert await queue.publish_extract(uuid.uuid4()) is False
    assert queue.status() == "unreachable"
    # Within the retry window the next publish doesn't try again.
    assert await queue.publish_extract(uuid.uuid4()) is False
    assert calls == [1]


async def test_publish_gives_up_on_a_connect_that_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hang() -> None:
        await asyncio.sleep(60)

    _unreachable(monkeypatch, hang)
    monkeypatch.setattr(queue, "CONNECT_DEADLINE_SECONDS", 0.1)
    assert await asyncio.wait_for(queue.publish_extract(uuid.uuid4()), 5) is False


async def test_dispatch_counts_what_was_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ok(_aid: uuid.UUID) -> bool:
        return True

    async def down(_aid: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(queue, "publish_extract", ok)
    monkeypatch.setattr(queue, "publish_convert", down)
    jobs = [queue.Job("extract", uuid.uuid4()), queue.Job("convert", uuid.uuid4())]
    assert await queue.dispatch(jobs) == 1


# ── readiness ────────────────────────────────────────────────────────────


def test_readyz_reports_an_unreachable_queue_as_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_checks() -> list[object]:
        return []

    monkeypatch.setattr(main, "run_readiness_checks", no_checks)
    c = TestClient(main.app)
    body = c.get("/readyz").json()
    assert body["status"] == "ok"
    assert body["queue"] == "disabled"

    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:1")
    queue._last_connect_failure = 0.0
    r = c.get("/readyz")
    assert r.status_code == 200
    assert r.json()["status"] == "degraded"
    assert r.json()["queue"] == "unreachable"


# ── post-connect outage backoff and bounded shutdown ─────────────────────


class _StubClient:
    """Minimal NATS client / JetStream stub for post-connect fault injection."""

    def __init__(self) -> None:
        self.is_closed = False
        self.is_connected = True
        self.publish_calls = 0
        self.close_calls = 0
        self.hang_publish = False
        self.publish_error: Exception | None = None
        self.hang_drain = False

    def jetstream(self) -> "_StubClient":
        return self

    async def add_stream(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def publish(self, _subject: str, _payload: bytes) -> None:
        self.publish_calls += 1
        if self.hang_publish:
            await asyncio.sleep(60)
        if self.publish_error is not None:
            raise self.publish_error

    async def drain(self) -> None:
        if self.hang_drain:
            await asyncio.sleep(60)
        self.is_closed = True

    async def close(self) -> None:
        self.close_calls += 1
        self.is_closed = True


async def test_post_connect_publish_timeout_triggers_backoff_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nats

    stub = _StubClient()

    async def fake_connect(*_args: object, **_kwargs: object) -> _StubClient:
        return stub

    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:4222")
    monkeypatch.setattr(nats, "connect", fake_connect)
    monkeypatch.setattr(queue, "PUBLISH_DEADLINE_SECONDS", 0.1)
    monkeypatch.setattr(queue, "CONNECT_RETRY_AFTER_SECONDS", 0.3)

    # Initial publish establishes the shared connection.
    assert await queue.publish_extract(uuid.uuid4()) is True
    assert queue.status() == "connected"
    stub.publish_calls = 0

    # Simulate a post-connect outage where JetStream publish hangs.
    stub.hang_publish = True
    jobs = [queue.Job("extract", uuid.uuid4()) for _ in range(10)]
    t0 = time.monotonic()
    sent = await queue.dispatch(jobs)
    elapsed = time.monotonic() - t0

    assert sent == 0
    assert stub.publish_calls == 1
    assert elapsed < 2 * queue.PUBLISH_DEADLINE_SECONDS
    assert queue.status() == "unreachable"

    # Once the server recovers and the backoff window expires, publishing works again.
    stub.hang_publish = False
    await asyncio.sleep(queue.CONNECT_RETRY_AFTER_SECONDS + 0.05)
    assert await queue.publish_extract(uuid.uuid4()) is True
    assert queue.status() == "connected"


async def test_post_connect_disconnect_backoff_clears_on_reconnected_cb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nats
    from nats.errors import ConnectionReconnectingError

    stub = _StubClient()
    reconnected_cb: Callable[[], Awaitable[None]] | None = None

    async def fake_connect(*_args: object, **kwargs: object) -> _StubClient:
        nonlocal reconnected_cb
        cb = kwargs.get("reconnected_cb")
        if callable(cb):
            reconnected_cb = cb  # type: ignore[assignment]
        return stub

    monkeypatch.setattr(settings, "nats_url", "nats://127.0.0.1:4222")
    monkeypatch.setattr(nats, "connect", fake_connect)
    monkeypatch.setattr(queue, "CONNECT_RETRY_AFTER_SECONDS", 60.0)

    assert await queue.publish_extract(uuid.uuid4()) is True
    assert reconnected_cb is not None
    stub.publish_calls = 0

    # Simulate client disconnect during an outage.
    stub.is_connected = False
    stub.publish_error = ConnectionReconnectingError()
    jobs = [queue.Job("extract", uuid.uuid4()) for _ in range(10)]
    assert await queue.dispatch(jobs) == 0
    assert stub.publish_calls == 1
    assert queue.status() == "unreachable"

    # Firing reconnected_cb clears backoff immediately without waiting 60 s.
    stub.is_connected = True
    stub.publish_error = None
    await reconnected_cb()
    assert queue.status() == "connected"
    assert await queue.publish_extract(uuid.uuid4()) is True
    assert stub.publish_calls == 2


async def test_close_bounds_hanging_drain_and_falls_back_to_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _StubClient()
    stub.hang_drain = True
    queue._nc = stub  # type: ignore[assignment]
    queue._js = stub  # type: ignore[assignment]
    monkeypatch.setattr(queue, "DRAIN_TIMEOUT_SECONDS", 0.1, raising=False)

    t0 = time.monotonic()
    await asyncio.wait_for(queue.close(), 1.0)
    elapsed = time.monotonic() - t0

    assert hasattr(queue, "DRAIN_TIMEOUT_SECONDS")
    assert elapsed < 0.5
    assert stub.close_calls == 1
    assert stub.is_closed is True
    assert queue._nc is None
    assert queue._js is None
