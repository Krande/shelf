"""A pin only hides other editions while the pinned one can be shown.

The pin row outlives its document being trashed, its space being
unsubscribed from, and the document being filed under another standard.
In each of those states the listing falls back to every edition, and the
choice applies again once the document is back.
"""

from dataclasses import dataclass

import pytest
from httpx import AsyncClient

from shelf.config import settings

from .helpers import login

ADMIN = "admin@example.com"


async def _space(client: AsyncClient, slug: str) -> str:
    r = await client.post("/api/spaces", json={"name": slug.title(), "slug": slug})
    assert r.status_code == 201, r.text
    return slug


async def _file(
    client: AsyncClient, item_id: str, label: str, designation: str = "EX-100"
) -> str:
    """File an item as an edition; returns the family's id."""
    r = await client.put(
        f"/api/items/{item_id}/revision",
        json={
            "body": "EX",
            "designation": designation,
            "label": label,
            "issued_on": f"{label}-01-01",
        },
    )
    assert r.status_code == 200, r.text
    return str(r.json()["family"]["id"])


async def _edition(client: AsyncClient, slug: str, label: str) -> tuple[str, str]:
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "standard", "data": {"title": f"EX-100:{label}"}},
    )
    assert r.status_code == 201, r.text
    item_id = str(r.json()["id"])
    return item_id, await _file(client, item_id, label)


@dataclass
class Library:
    """`lib` holds the 2010 edition and inherits `parent`, which holds
    the 2020 one; `lib` pins 2020."""

    old: str
    new: str
    family: str


@pytest.fixture
async def lib(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> Library:
    monkeypatch.setattr(settings, "admin_emails", [ADMIN])
    await login(client, ADMIN)
    await _space(client, "parent")
    await _space(client, "lib")
    r = await client.patch("/api/spaces/parent/settings", json={"subscribable": True})
    assert r.status_code == 200, r.text
    await _subscribe(client)
    old, family = await _edition(client, "lib", "2010")
    new, _ = await _edition(client, "parent", "2020")
    r = await client.put(f"/api/spaces/lib/pins/{family}", json={"item_id": new})
    assert r.status_code == 200, r.text
    assert await _listed(client) == {new}
    assert await _pinned(client) == [new]
    return Library(old=old, new=new, family=family)


async def _subscribe(client: AsyncClient) -> None:
    r = await client.post("/api/spaces/lib/inherits", json={"parent_slug": "parent"})
    assert r.status_code in (200, 201), r.text


async def _trash(client: AsyncClient, item_id: str) -> None:
    r = await client.delete(f"/api/items/{item_id}")
    assert r.status_code == 204, r.text


async def _listed(client: AsyncClient, **params: str) -> set[str]:
    r = await client.get("/api/spaces/lib/items", params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == len(body["items"])
    return {i["id"] for i in body["items"]}


async def _pinned(client: AsyncClient) -> list[str]:
    r = await client.get("/api/spaces/lib/pins")
    assert r.status_code == 200, r.text
    return [p["item_id"] for p in r.json()]


async def _flagged(client: AsyncClient, item_id: str) -> list[str]:
    """The editions the revision dropdown marks as pinned in `lib`."""
    r = await client.get(f"/api/items/{item_id}/revisions", params={"space": "lib"})
    assert r.status_code == 200, r.text
    return [rev["item_id"] for rev in r.json()["revisions"] if rev["is_pinned"]]


async def test_a_trashed_pinned_edition_hides_nothing(
    client: AsyncClient, lib: Library
) -> None:
    await _trash(client, lib.new)
    assert await _listed(client) == {lib.old}
    assert await _pinned(client) == []

    r = await client.post(f"/api/items/{lib.new}/restore")
    assert r.status_code == 200, r.text
    assert await _listed(client) == {lib.new}
    assert await _pinned(client) == [lib.new]


async def test_an_unsubscribed_pinned_edition_hides_nothing(
    client: AsyncClient, lib: Library
) -> None:
    r = await client.delete("/api/spaces/lib/inherits/parent")
    assert r.status_code == 204, r.text
    assert await _listed(client) == {lib.old}
    assert await _pinned(client) == []
    # Still readable by this user in its own space, but not `lib`'s pin.
    assert await _flagged(client, lib.old) == []

    await _subscribe(client)
    assert await _listed(client) == {lib.new}
    assert await _pinned(client) == [lib.new]
    assert await _flagged(client, lib.old) == [lib.new]


async def test_a_pinned_edition_moved_to_another_standard_hides_nothing(
    client: AsyncClient, lib: Library
) -> None:
    await _file(client, lib.new, "2020", designation="EX-200")
    assert await _listed(client) == {lib.old, lib.new}
    # Not listed as EX-100's choice with an EX-200 label either.
    assert await _pinned(client) == []

    await _file(client, lib.new, "2020")
    assert await _listed(client) == {lib.new}
    assert await _pinned(client) == [lib.new]


async def test_the_trash_shows_every_trashed_edition(
    client: AsyncClient, lib: Library
) -> None:
    """Pins choose among the documents in the library. In the trash, a
    passed-over edition has to be findable to be restored."""
    await _trash(client, lib.old)
    assert await _listed(client, status="trashed") == {lib.old}
    assert await _listed(client, status="all") == {lib.old, lib.new}
    assert await _listed(client) == {lib.new}

    await _trash(client, lib.new)
    assert await _listed(client, status="trashed") == {lib.old, lib.new}


async def test_an_active_sibling_stays_hidden_with_status_all(
    client: AsyncClient, lib: Library
) -> None:
    assert await _listed(client, status="all") == {lib.new}
    assert await _listed(client, status="all", revisions="all") == {lib.old, lib.new}
