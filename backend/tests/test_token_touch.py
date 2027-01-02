"""Throttled api_tokens.last_used_at updates on bearer-authenticated requests."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore
from sqlalchemy import event, select, text, update

from shelf.auth.tokens import LAST_USED_TOUCH_INTERVAL, mint
from shelf.db import engine, session_factory
from shelf.models import ApiToken, User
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


@contextmanager
def _count_token_updates() -> Iterator[list[str]]:
    """Record every SQL statement executing an UPDATE against api_tokens."""
    updates: list[str] = []

    def _before_cursor_execute(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        normalized = " ".join(statement.lower().split())
        if "update api_tokens" in normalized:
            updates.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield updates
    finally:
        event.remove(
            engine.sync_engine, "before_cursor_execute", _before_cursor_execute
        )


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    r = await client.post("/auth/dev-login", json={"email": email})
    assert r.status_code == 200, r.text
    me = await client.get("/api/me")
    return f"u-{me.json()['id'].replace('-', '')[:8]}"


async def _make_token(
    client: AsyncClient, **overrides: object
) -> tuple[str, dict[str, Any]]:
    payload: dict[str, object] = {
        "name": "touch-test",
        "scopes": ["search"],
    }
    payload.update(overrides)
    r = await client.post("/api/me/tokens", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    return body["plaintext"], body


async def _get_last_used_at(token_id: uuid.UUID) -> datetime | None:
    async with session_factory() as db:
        token = await db.get(ApiToken, token_id)
        assert token is not None
        return token.last_used_at


async def _mint_worker_token(email: str = "worker@shelf.local") -> tuple[str, uuid.UUID]:
    async with session_factory() as db:
        user = (
            await db.execute(select(User).where(User.email == email))
        ).scalar_one_or_none()
        if user is None:
            user = User(email=email, display_name="Worker")
            db.add(user)
            await db.flush()
        minted = mint()
        token = ApiToken(
            user_id=user.id,
            name="test-worker",
            token_hash=minted.token_hash,
            prefix=minted.prefix,
            scopes=["worker"],
        )
        db.add(token)
        await db.commit()
        return minted.plaintext, token.id


async def test_last_used_at_throttled_within_interval(client: AsyncClient) -> None:
    """First use sets last_used_at; repeated requests within the interval emit
    zero UPDATE api_tokens statements; stale timestamps are updated again."""
    await _login(client)
    plaintext, body = await _make_token(client, scopes=["search"])
    token_id = uuid.UUID(body["id"])
    headers = {"Authorization": f"Bearer {plaintext}"}
    client.cookies.clear()

    assert await _get_last_used_at(token_id) is None

    with _count_token_updates() as updates:
        r = await client.get("/api/v1/spaces", headers=headers)
        assert r.status_code == 200, r.text
        first_used = await _get_last_used_at(token_id)
        assert first_used is not None
        assert len(updates) == 1

        for _ in range(5):
            r = await client.get("/api/v1/spaces", headers=headers)
            assert r.status_code == 200, r.text

        assert len(updates) == 1
        assert await _get_last_used_at(token_id) == first_used

        stale_ts = datetime.now(UTC) - LAST_USED_TOUCH_INTERVAL - timedelta(seconds=5)
        async with session_factory() as db:
            await db.execute(
                update(ApiToken)
                .where(ApiToken.id == token_id)
                .values(last_used_at=stale_ts)
            )
            await db.commit()

        # Backdating used UPDATE api_tokens directly; reset counter to observe
        # only the next request's touch.
        updates.clear()

        r = await client.get("/api/v1/spaces", headers=headers)
        assert r.status_code == 200, r.text
        assert len(updates) == 1
        refreshed = await _get_last_used_at(token_id)
        assert refreshed is not None
        assert refreshed > first_used


async def test_write_route_does_not_flush_duplicate_token_update(
    client: AsyncClient,
) -> None:
    """Touching last_used_at before a write handler leaves db.dirty clean so
    the handler's own commit does not emit a second UPDATE api_tokens."""
    await _login(client)
    plaintext, _ = await _make_token(client, scopes=["upload", "search"])
    headers = {"Authorization": f"Bearer {plaintext}"}
    client.cookies.clear()

    with _count_token_updates() as updates:
        r = await client.post(
            "/api/v1/items",
            headers=headers,
            json={"item_type": "document", "data": {"title": "First"}},
        )
        assert r.status_code == 201, r.text
        assert len(updates) == 1

        r = await client.post(
            "/api/v1/items",
            headers=headers,
            json={"item_type": "document", "data": {"title": "Second"}},
        )
        assert r.status_code == 201, r.text
        assert len(updates) == 1


async def test_concurrent_read_does_not_block_on_token_row_lock(
    client: AsyncClient,
) -> None:
    """Once touched, a bearer-authenticated read does not acquire a row lock
    on api_tokens and completes while another transaction holds FOR UPDATE."""
    await _login(client)
    plaintext, body = await _make_token(client, scopes=["search"])
    token_id = uuid.UUID(body["id"])
    headers = {"Authorization": f"Bearer {plaintext}"}
    client.cookies.clear()

    r = await client.get("/api/v1/spaces", headers=headers)
    assert r.status_code == 200, r.text

    async with engine.begin() as lock_conn:
        locked = (
            await lock_conn.execute(
                text("SELECT id FROM api_tokens WHERE id = :id FOR UPDATE"),
                {"id": token_id},
            )
        ).scalar_one()
        assert locked == token_id

        with _count_token_updates() as updates:
            resp = await asyncio.wait_for(
                client.get("/api/v1/spaces", headers=headers),
                timeout=2.0,
            )
            assert resp.status_code == 200, resp.text
            assert updates == []


async def test_worker_token_last_used_at_is_throttled(
    client: AsyncClient,
) -> None:
    """Worker-scoped tokens share the same throttled last_used_at touch."""
    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "W"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "w.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    await store_upload(att["id"])
    await client.post(f"/api/attachments/{att['id']}/complete")

    plaintext, token_id = await _mint_worker_token()
    headers = {"Authorization": f"Bearer {plaintext}"}
    client.cookies.clear()

    assert await _get_last_used_at(token_id) is None

    with _count_token_updates() as updates:
        r = await client.get(
            f"/api/v1/worker/attachments/{att['id']}", headers=headers
        )
        assert r.status_code == 200, r.text
        first_used = await _get_last_used_at(token_id)
        assert first_used is not None
        assert len(updates) == 1

        for _ in range(5):
            r = await client.get(
                f"/api/v1/worker/attachments/{att['id']}", headers=headers
            )
            assert r.status_code == 200, r.text

        assert len(updates) == 1
        assert await _get_last_used_at(token_id) == first_used

        stale_ts = datetime.now(UTC) - LAST_USED_TOUCH_INTERVAL - timedelta(seconds=5)
        async with session_factory() as db:
            await db.execute(
                update(ApiToken)
                .where(ApiToken.id == token_id)
                .values(last_used_at=stale_ts)
            )
            await db.commit()

        updates.clear()

        r = await client.get(
            f"/api/v1/worker/attachments/{att['id']}", headers=headers
        )
        assert r.status_code == 200, r.text
        assert len(updates) == 1
        refreshed = await _get_last_used_at(token_id)
        assert refreshed is not None
        assert refreshed > first_used
