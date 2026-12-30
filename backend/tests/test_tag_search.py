"""The token search filters by the same tags as the space's own list."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient

from shelf.config import settings
from shelf.db import session_factory
from shelf.models import Item, ItemTag, Space, Tag

from .helpers import get_me, login


@pytest.fixture
async def slug(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> str:
    """The personal space of a signed-in user who may make tokens."""
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    return f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"


async def _token(client: AsyncClient, **limits: Any) -> str:
    r = await client.post("/api/me/tokens", json={"name": "t", "scopes": ["search"], **limits})
    assert r.status_code == 201, r.text
    return str(r.json()["plaintext"])


async def _item(client: AsyncClient, slug: str, title: str, *tags: str, **data: Any) -> str:
    """An item tagged the way the web page does it."""
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": title, **data}},
    )
    assert r.status_code == 201, r.text
    item_id = str(r.json()["id"])
    known = {t["name"]: t["id"] for t in (await client.get(f"/api/spaces/{slug}/tags")).json()}
    for name in tags:
        if name not in known:
            made = await client.post(f"/api/spaces/{slug}/tags", json={"name": name})
            known[name] = made.json()["id"]
    r = await client.put(f"/api/items/{item_id}/tags", json={"tag_ids": [known[n] for n in tags]})
    assert r.status_code == 200, r.text
    return item_id


async def _api(client: AsyncClient, token: str, *tags: str) -> set[str]:
    r = await client.get(
        "/api/v1/search",
        headers={"Authorization": f"Bearer {token}"},
        params={"tag": list(tags)},
    )
    assert r.status_code == 200, r.text
    return {it["id"] for it in r.json()}


async def _web(client: AsyncClient, slug: str, *tags: str) -> set[str]:
    r = await client.get(f"/api/spaces/{slug}/items", params={"tag": list(tags)})
    assert r.status_code == 200, r.text
    return {it["id"] for it in r.json()["items"]}


async def test_both_searches_find_the_same_tagged_items(client: AsyncClient, slug: str) -> None:
    both = await _item(client, slug, "both", "Blue", "Round")
    blue = await _item(client, slug, "blue", "Blue")
    plain = await _item(client, slug, "plain")
    trashed = await _item(client, slug, "trashed", "Blue")
    assert (await client.delete(f"/api/items/{trashed}")).status_code in (200, 204)
    token = await _token(client)

    for tags, expected in [
        (("Blue",), {both, blue}),
        (("bLUE",), {both, blue}),
        ((" Blue ",), {both, blue}),
        (("Blue", "Round"), {both}),
        (("Blue", "absent"), set()),
        (("", " "), {both, blue, plain}),
        (("", "Round"), {both}),
    ]:
        assert await _web(client, slug, *tags) == expected, tags
        assert await _api(client, token, *tags) == expected, tags


async def test_a_tags_list_in_the_metadata_still_matches(client: AsyncClient, slug: str) -> None:
    """`data` is stored as sent, so it can hold a list of its own. The
    two sources may each supply one of the tags asked for."""
    listed = await _item(client, slug, "listed", "Round", tags=["Blue"])
    token = await _token(client)
    assert await _api(client, token, "Blue") == {listed}
    assert await _api(client, token, "Blue", "round") == {listed}
    assert await _web(client, slug, "Blue") == set()


async def test_token_limits_hold_for_tags(client: AsyncClient, slug: str) -> None:
    filed = await _item(client, slug, "filed", "Blue")
    loose = await _item(client, slug, "loose", "Blue")
    folder = (await client.post(f"/api/spaces/{slug}/collections", json={"name": "F"})).json()
    r = await client.put(f"/api/items/{filed}/collections", json={"collection_ids": [folder["id"]]})
    assert r.status_code in (200, 204), r.text
    r = await client.post("/api/spaces", json={"name": "Other", "slug": "other"})
    assert r.status_code == 201, r.text
    elsewhere = await _item(client, "other", "elsewhere", "Blue")

    assert await _api(client, await _token(client), "blue") == {filed, loose, elsewhere}
    other_only = await _token(client, allowed_space_ids=[r.json()["id"]])
    assert await _api(client, other_only, "blue") == {elsewhere}
    folder_only = await _token(client, allowed_collection_ids=[folder["id"]])
    assert await _api(client, folder_only, "blue") == {filed}


async def test_a_tag_of_an_unreadable_space_does_not_count(client: AsyncClient, slug: str) -> None:
    """Even on a row that joins it to an item the token may read."""
    item = await _item(client, slug, "item")
    async with session_factory() as db:
        row = await db.get(Item, uuid.UUID(item))
        assert row is not None
        hidden = Space(slug="hidden", name="hidden", owner_id=row.created_by)
        db.add(hidden)
        await db.flush()
        tag = Tag(space_id=hidden.id, name="Blue")
        db.add(tag)
        await db.flush()
        db.add(ItemTag(item_id=row.id, tag_id=tag.id))
        await db.commit()
        main = str(row.space_id)
    assert await _api(client, await _token(client, allowed_space_ids=[main]), "Blue") == set()
