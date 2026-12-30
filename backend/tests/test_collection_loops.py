"""Folder moves that race each other, and trees that already hold a loop.

`collections.parent_id` has no cycle check in the schema, so only the API
keeps the tree a tree. The first half holds a transaction open to put two
requests in a known order; the second writes a loop straight into the
database and checks that nothing which follows parent_id gets stuck.
"""

import asyncio
import io
import json
import signal
import zipfile
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from shelf.config import settings
from shelf.db import engine
from shelf.services import storage

from .helpers import get_me, login, serve_objects

# Long enough for a loaded machine, short enough to report a walk that
# never ends as a failure rather than as a stuck run.
_TIMEOUT = 10


@asynccontextmanager
async def _must_end() -> AsyncIterator[None]:
    """Fail what runs longer than _TIMEOUT, whether it waits or spins.

    A walk whose rows are all in the session already never gives the event
    loop a turn, so asyncio's timeout can't fire; the signal gets through.
    """

    def stop(*_: object) -> None:
        raise TimeoutError("never gave the event loop a turn")

    # Windows has no SIGALRM, and only the first guard.
    alarm = hasattr(signal, "SIGALRM")
    if alarm:
        previous = signal.signal(signal.SIGALRM, stop)
        signal.alarm(_TIMEOUT + 5)
    try:
        async with asyncio.timeout(_TIMEOUT):
            yield
    finally:
        if alarm:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)


async def _login(client: AsyncClient) -> str:
    await login(client, "alice@example.com")
    return f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"


async def _folder(
    client: AsyncClient, slug: str, name: str, parent: str | None = None
) -> str:
    r = await client.post(
        f"/api/spaces/{slug}/collections", json={"name": name, "parent_id": parent}
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _doc(client: AsyncClient, slug: str, title: str, folder: str) -> str:
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": title}},
    )
    assert r.status_code == 201, r.text
    item_id = str(r.json()["id"])
    r = await client.put(f"/api/items/{item_id}/collections/{folder}")
    assert r.status_code == 204, r.text
    return item_id


async def _token(client: AsyncClient, **limits: Any) -> dict[str, str]:
    r = await client.post(
        "/api/me/tokens",
        json={"name": "t", "scopes": ["search", "upload"], **limits},
    )
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['plaintext']}"}


async def _rows(client: AsyncClient, slug: str) -> dict[str, dict[str, Any]]:
    r = await client.get(f"/api/spaces/{slug}/collections")
    assert r.status_code == 200, r.text
    return {c["name"]: c for c in r.json()}


async def _parents(client: AsyncClient, slug: str) -> dict[str, str | None]:
    return {n: c["parent_id"] for n, c in (await _rows(client, slug)).items()}


async def _set_parent(conn: AsyncConnection, folder: str, parent: str) -> None:
    await conn.execute(
        text("UPDATE collections SET parent_id = :parent WHERE id = :id"),
        {"parent": parent, "id": folder},
    )


@asynccontextmanager
async def _space_locked(slug: str) -> AsyncIterator[AsyncConnection]:
    """Another transaction in the middle of a move in this space."""
    async with engine.connect() as conn:
        await conn.execute(
            text("SELECT id FROM spaces WHERE slug = :slug FOR NO KEY UPDATE"),
            {"slug": slug},
        )
        yield conn


async def _start(
    *requests: Coroutine[Any, Any, Response],
) -> tuple[list[asyncio.Task[Response]], bool]:
    """Send the requests, and whether all of them are still waiting."""
    tasks = [asyncio.create_task(r) for r in requests]
    done, _ = await asyncio.wait(tasks, timeout=0.5)
    return tasks, not done


# ── Moves at the same time ───────────────────────────────────────────────────


async def test_a_move_sees_the_one_that_was_under_way(client: AsyncClient) -> None:
    slug = await _login(client)
    a, b = await _folder(client, slug, "A"), await _folder(client, slug, "B")

    async with _space_locked(slug) as other:
        await _set_parent(other, a, b)
        [move], waited = await _start(
            client.patch(f"/api/collections/{b}", json={"parent_id": a})
        )
        await other.commit()
        r = await move

    assert r.status_code == 400, r.text
    assert r.json()["detail"] == "Reparenting would create a cycle"
    assert await _parents(client, slug) == {"A": b, "B": None}
    assert waited


async def test_only_one_of_two_opposite_moves_succeeds(client: AsyncClient) -> None:
    """Both have loaded their folder, at the root, before either may go on."""
    slug = await _login(client)
    a, b = await _folder(client, slug, "A"), await _folder(client, slug, "B")

    async with _space_locked(slug) as other:
        moves, waited = await _start(
            client.patch(f"/api/collections/{a}", json={"parent_id": b}),
            client.patch(f"/api/collections/{b}", json={"parent_id": a}),
        )
        await other.rollback()
        answers = await asyncio.gather(*moves)

    assert waited
    assert sorted(r.status_code for r in answers) == [200, 400]
    first = answers[0].status_code == 200
    assert await _parents(client, slug) == (
        {"A": b, "B": None} if first else {"A": None, "B": a}
    )


async def test_a_waiting_move_starts_from_where_the_folder_is_now(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The folder went from the root into P meanwhile: P's other child is
    renumbered, the log names P as the old parent, and the rename sent with
    the move is kept."""
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    slug = await _login(client)
    folder, p, q = [await _folder(client, slug, n) for n in ("A", "P", "Q")]
    await _folder(client, slug, "Sibling", p)

    async with _space_locked(slug) as other:
        await _set_parent(other, folder, p)
        await other.execute(
            text("UPDATE collections SET position = 1 WHERE name = 'Sibling'")
        )
        [move], waited = await _start(
            client.patch(
                f"/api/collections/{folder}",
                json={"parent_id": q, "name": "Renamed", "description": "Text"},
            )
        )
        await other.commit()
        r = await move

    assert waited
    assert r.status_code == 200, r.text
    rows = await _rows(client, slug)
    assert rows["Renamed"]["parent_id"] == q
    assert rows["Renamed"]["description"] == "Text"
    assert rows["Sibling"]["position"] == 0

    await login(client, "admin@example.com")
    log = await client.get("/api/admin/audit", params={"action": "collection.update"})
    assert [e["details"] for e in log.json()["events"]] == [
        {"name": ["A", "Renamed"], "parent": ["P", "Q"], "fields": ["description"]}
    ]


@pytest.mark.parametrize("gone", ["folder", "parent"])
async def test_a_waiting_move_of_or_into_a_deleted_folder_is_404(
    client: AsyncClient, gone: str
) -> None:
    slug = await _login(client)
    ids = {n: await _folder(client, slug, n) for n in ("folder", "parent")}

    async with _space_locked(slug) as other:
        await other.execute(
            text("DELETE FROM collections WHERE id = :id"), {"id": ids[gone]}
        )
        [move], waited = await _start(
            client.patch(
                f"/api/collections/{ids['folder']}", json={"parent_id": ids["parent"]}
            )
        )
        await other.commit()
        r = await move

    assert waited
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "Collection not found"


async def test_what_moves_nothing_does_not_wait_for_a_move(
    client: AsyncClient,
) -> None:
    slug = await _login(client)
    a = await _folder(client, slug, "A")

    async with _space_locked(slug):
        async with _must_end():
            r = await client.patch(f"/api/collections/{a}", json={"name": "B"})
            assert r.status_code == 200, r.text
            # Inserts take a key lock on the space they reference.
            await _folder(client, slug, "New", a)


@pytest.mark.parametrize("route", ["/api/collections", "/api/v1/collections"])
async def test_a_delete_waits_for_a_move(client: AsyncClient, route: str) -> None:
    """The folder went into P meanwhile, so it is P's children that close
    up, and the root's that stay as they are."""
    slug = await _login(client)
    folder, p = await _folder(client, slug, "A"), await _folder(client, slug, "P")
    await _folder(client, slug, "Sibling", p)
    headers = await _token(client)

    async with _space_locked(slug) as other:
        await _set_parent(other, folder, p)
        await other.execute(
            text("UPDATE collections SET position = 1 WHERE name = 'Sibling'")
        )
        [delete], waited = await _start(
            client.delete(f"{route}/{folder}", headers=headers)
        )
        await other.commit()
        r = await delete

    assert waited
    assert r.status_code == 204, r.text
    rows = await _rows(client, slug)
    assert set(rows) == {"P", "Sibling"}
    assert rows["Sibling"]["position"] == 0


@pytest.mark.parametrize("route", ["/api/collections", "/api/v1/collections"])
async def test_a_waiting_delete_of_a_deleted_folder_is_404(
    client: AsyncClient, route: str
) -> None:
    slug = await _login(client)
    folder = await _folder(client, slug, "A")
    headers = await _token(client)

    async with _space_locked(slug) as other:
        await other.execute(
            text("DELETE FROM collections WHERE id = :id"), {"id": folder}
        )
        [delete], waited = await _start(
            client.delete(f"{route}/{folder}", headers=headers)
        )
        await other.commit()
        r = await delete

    assert waited
    assert r.status_code == 404, r.text


async def test_a_waiting_delete_checks_what_is_below_the_folder_now(
    client: AsyncClient,
) -> None:
    """A folder the token doesn't cover went into the one it does, and
    would be deleted along with it."""
    slug = await _login(client)
    inside = await _folder(client, slug, "Inside")
    outside = await _folder(client, slug, "Outside")
    headers = await _token(
        client, allowed_collection_ids=[inside], include_descendants=False
    )

    async with _space_locked(slug) as other:
        await _set_parent(other, outside, inside)
        [delete], waited = await _start(
            client.delete(f"/api/v1/collections/{inside}", headers=headers)
        )
        await other.commit()
        r = await delete

    assert waited
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "Token cannot delete that collection"
    assert await _parents(client, slug) == {"Inside": None, "Outside": inside}


# ── A loop that is already there ─────────────────────────────────────────────


async def _loop(client: AsyncClient) -> tuple[str, str, str]:
    """A space whose folders A and B are each other's parent."""
    slug = await _login(client)
    a = await _folder(client, slug, "A")
    b = await _folder(client, slug, "B", a)
    async with engine.begin() as conn:
        await _set_parent(conn, a, b)
    return slug, a, b


async def test_moving_a_folder_to_the_root_undoes_a_loop(client: AsyncClient) -> None:
    slug, a, _ = await _loop(client)
    async with _must_end():
        r = await client.patch(f"/api/collections/{a}", json={"parent_id": None})
    assert r.status_code == 200, r.text
    assert await _parents(client, slug) == {"A": None, "B": a}


async def test_moving_a_folder_below_a_loop_ends(client: AsyncClient) -> None:
    slug, a, b = await _loop(client)
    c = await _folder(client, slug, "C")
    async with _must_end():
        r = await client.patch(f"/api/collections/{c}", json={"parent_id": a})
    assert r.status_code == 200, r.text
    assert await _parents(client, slug) == {"A": b, "B": a, "C": a}


async def test_token_api_creates_a_folder_below_a_loop(client: AsyncClient) -> None:
    _, a, _ = await _loop(client)
    headers = await _token(client)
    async with _must_end():
        r = await client.post(
            "/api/v1/collections", json={"name": "C", "parent_id": a}, headers=headers
        )
    assert r.status_code == 201, r.text
    assert r.json()["path"] == "B / A / C"


async def test_token_api_lists_folders_with_a_loop(client: AsyncClient) -> None:
    slug, a, _ = await _loop(client)
    await _folder(client, slug, "C", a)
    top = await _folder(client, slug, "Top")
    await _folder(client, slug, "Sub", top)
    headers = await _token(client)
    async with _must_end():
        r = await client.get("/api/v1/collections", headers=headers)
    assert r.status_code == 200, r.text
    assert {c["name"]: c["path"] for c in r.json()} == {
        "A": "B / A",
        "B": "A / B",
        "C": "B / A / C",
        "Top": "Top",
        "Sub": "Top / Sub",
    }


async def test_subcollection_listing_of_a_folder_in_a_loop(
    client: AsyncClient,
) -> None:
    slug, a, b = await _loop(client)
    await _doc(client, slug, "In A", a)
    in_b = await _doc(client, slug, "In B", b)
    async with _must_end():
        r = await client.get(
            f"/api/spaces/{slug}/items",
            params={"collection": a, "collection_scope": "subcollections"},
        )
    assert r.status_code == 200, r.text
    assert [i["id"] for i in r.json()["items"]] == [in_b]


async def test_whole_space_zip_keeps_documents_filed_in_a_loop(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No root leads to the loop's folders, so the archive has none for
    them; their documents go at its root like unfiled ones."""

    async def body(key: str) -> bytes:
        return b"%PDF-1.4"

    async def presign(key: str, **_: object) -> str:
        return f"https://memory/{key}"

    serve_objects(monkeypatch, body)
    monkeypatch.setattr(storage, "presign_upload", presign)

    slug, a, _ = await _loop(client)
    top = await _folder(client, slug, "Top")
    in_a = await _doc(client, slug, "In A", a)
    in_top = await _doc(client, slug, "In Top", top)
    for item, name in ((in_a, "a.pdf"), (in_top, "top.pdf")):
        r = await client.post(
            f"/api/items/{item}/attachments",
            json={"filename": name, "content_type": "application/pdf"},
        )
        assert r.status_code == 201, r.text

    async with _must_end():
        r = await client.get(
            f"/api/spaces/{slug}/attachments-zip", params={"whole_space": True}
        )
    assert r.status_code == 200, r.text
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert {"a.pdf", "Top/top.pdf"} <= set(zf.namelist())
    index = json.loads(zf.read("index.json"))
    assert [c["id"] for c in index["collections"]] == [top]
    assert {i["id"]: i["collection_ids"] for i in index["items"]} == {
        in_a: [],
        in_top: [top],
    }
