"""Integration tests for collections + item membership."""

import asyncio
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from shelf.config import settings
from shelf.db import engine

from .helpers import login


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    r = await client.post("/auth/dev-login", json={"email": email})
    assert r.status_code == 200, r.text
    me = await client.get("/api/me")
    user_id = me.json()["id"]
    return f"u-{user_id.replace('-', '')[:8]}"


async def test_item_collection_membership_round_trip(client: AsyncClient) -> None:
    slug = await _login(client)
    coll = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "ML"}
        )
    ).json()
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "paper"}},
        )
    ).json()
    assert item["collection_ids"] == []

    r = await client.put(
        f"/api/items/{item['id']}/collections",
        json={"collection_ids": [coll["id"]]},
    )
    assert r.status_code == 200
    assert r.json() == [coll["id"]]

    fetched = (await client.get(f"/api/items/{item['id']}")).json()
    assert fetched["collection_ids"] == [coll["id"]]

    # Filtering items by collection returns the membership.
    listing = (
        await client.get(
            f"/api/spaces/{slug}/items", params={"collection": coll["id"]}
        )
    ).json()
    assert listing["total"] == 1
    assert [r["id"] for r in listing["items"]] == [item["id"]]

    # Replacing the set with [] unfiles the item.
    await client.put(
        f"/api/items/{item['id']}/collections", json={"collection_ids": []}
    )
    refetched = (await client.get(f"/api/items/{item['id']}")).json()
    assert refetched["collection_ids"] == []


async def test_unfiled_filter(client: AsyncClient) -> None:
    slug = await _login(client)
    coll = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "C"}
        )
    ).json()
    filed = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "filed"}},
        )
    ).json()
    unfiled = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "unfiled"}},
        )
    ).json()
    await client.put(
        f"/api/items/{filed['id']}/collections",
        json={"collection_ids": [coll["id"]]},
    )

    rows = (
        await client.get(
            f"/api/spaces/{slug}/items", params={"collection": "unfiled"}
        )
    ).json()
    assert rows["total"] == 1
    assert [r["id"] for r in rows["items"]] == [unfiled["id"]]


async def test_delete_collection_unlinks_items_only(client: AsyncClient) -> None:
    slug = await _login(client)
    coll = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "C"}
        )
    ).json()
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    await client.put(
        f"/api/items/{item['id']}/collections",
        json={"collection_ids": [coll["id"]]},
    )

    r = await client.delete(f"/api/collections/{coll['id']}")
    assert r.status_code == 204

    # Item itself stays put; just the membership goes.
    fetched = (await client.get(f"/api/items/{item['id']}")).json()
    assert fetched["collection_ids"] == []


async def test_reparent_cycle_rejected(client: AsyncClient) -> None:
    slug = await _login(client)
    a = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "A"}
        )
    ).json()
    b = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "B", "parent_id": a["id"]},
        )
    ).json()
    # Reparent A under B → cycle.
    r = await client.patch(
        f"/api/collections/{a['id']}", json={"parent_id": b["id"]}
    )
    assert r.status_code == 400


async def test_collection_description_round_trip(client: AsyncClient) -> None:
    slug = await _login(client)
    coll = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "Papers", "description": "  reading queue  "},
        )
    ).json()
    # Whitespace gets trimmed on the way in.
    assert coll["description"] == "reading queue"

    updated = (
        await client.patch(
            f"/api/collections/{coll['id']}", json={"description": "  "}
        )
    ).json()
    # Empty / whitespace-only clears the description.
    assert updated["description"] is None

    updated = (
        await client.patch(
            f"/api/collections/{coll['id']}", json={"description": "v2"}
        )
    ).json()
    assert updated["description"] == "v2"


async def test_create_and_list_collections(client: AsyncClient) -> None:
    slug = await _login(client)
    names = ["one", "two", "three"]
    created = []
    for name in names:
        r = await client.post(
            f"/api/spaces/{slug}/collections", json={"name": name}
        )
        assert r.status_code == 201, r.text
        created.append(r.json())
    assert [c["name"] for c in created] == names
    assert all(c["parent_id"] is None for c in created)
    # Insertion order = position order.
    assert [c["position"] for c in created] == [0, 1, 2]

    listing = (await client.get(f"/api/spaces/{slug}/collections")).json()
    assert [c["id"] for c in listing] == [c["id"] for c in created]


async def test_reorder_within_parent(client: AsyncClient) -> None:
    slug = await _login(client)
    a = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "A"}
        )
    ).json()
    b = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "B"}
        )
    ).json()
    c = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "C"}
        )
    ).json()
    # Move C to the very front.
    r = await client.patch(
        f"/api/collections/{c['id']}", json={"position": 0}
    )
    assert r.status_code == 200, r.text
    listing = (await client.get(f"/api/spaces/{slug}/collections")).json()
    assert [row["name"] for row in listing] == ["C", "A", "B"]
    assert [row["position"] for row in listing] == [0, 1, 2]

    # Beyond-end clamps to end.
    await client.patch(
        f"/api/collections/{a['id']}", json={"position": 99}
    )
    listing = (await client.get(f"/api/spaces/{slug}/collections")).json()
    assert [row["name"] for row in listing] == ["C", "B", "A"]
    # Reference b so the linter doesn't complain about an unused name.
    assert b["id"] in [row["id"] for row in listing]


async def test_reparent_and_reposition(client: AsyncClient) -> None:
    slug = await _login(client)
    p1 = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "P1"}
        )
    ).json()
    p2 = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "P2"}
        )
    ).json()
    a = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "A", "parent_id": p1["id"]},
        )
    ).json()
    b = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "B", "parent_id": p1["id"]},
        )
    ).json()
    assert [a["position"], b["position"]] == [0, 1]
    # Move A under P2 at position 0.
    moved = (
        await client.patch(
            f"/api/collections/{a['id']}",
            json={"parent_id": p2["id"], "position": 0},
        )
    ).json()
    assert moved["parent_id"] == p2["id"]
    assert moved["position"] == 0

    listing = (await client.get(f"/api/spaces/{slug}/collections")).json()
    by_name = {c["name"]: c for c in listing}
    # B re-packed back to position 0 under P1.
    assert by_name["B"]["parent_id"] == p1["id"]
    assert by_name["B"]["position"] == 0
    assert by_name["A"]["parent_id"] == p2["id"]
    assert by_name["A"]["position"] == 0


async def test_reparent_to_root(client: AsyncClient) -> None:
    slug = await _login(client)
    p = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "P"}
        )
    ).json()
    c = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "C", "parent_id": p["id"]},
        )
    ).json()
    # parent_id explicitly null = move to root.
    moved = (
        await client.patch(
            f"/api/collections/{c['id']}", json={"parent_id": None}
        )
    ).json()
    assert moved["parent_id"] is None


async def test_delete_repacks_positions(client: AsyncClient) -> None:
    slug = await _login(client)
    created = []
    for name in ["A", "B", "C", "D"]:
        created.append(
            (
                await client.post(
                    f"/api/spaces/{slug}/collections", json={"name": name}
                )
            ).json()
        )
    # Delete B; A/C/D should renumber to 0/1/2.
    await client.delete(f"/api/collections/{created[1]['id']}")
    listing = (await client.get(f"/api/spaces/{slug}/collections")).json()
    assert [c["name"] for c in listing] == ["A", "C", "D"]
    assert [c["position"] for c in listing] == [0, 1, 2]


async def test_other_users_cannot_see_collections(client: AsyncClient) -> None:
    alice_slug = await _login(client, "alice@example.com")
    coll = (
        await client.post(
            f"/api/spaces/{alice_slug}/collections", json={"name": "private"}
        )
    ).json()

    await client.post("/auth/logout")
    await _login(client, "mallory@example.com")

    r = await client.get(f"/api/spaces/{alice_slug}/collections")
    assert r.status_code == 404
    r = await client.get(f"/api/collections/{coll['id']}")
    # No GET endpoint, but the PATCH/DELETE/list path resolves the same way.
    r = await client.delete(f"/api/collections/{coll['id']}")
    assert r.status_code == 404


async def test_collection_from_another_space_is_not_a_silent_empty_list(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale filter must say so rather than look like an empty space.

    The library carried ?collection= across a space switch, so listing
    the target filtered by a folder only the source had. The join
    matched nothing and the response was 200 with no items, which reads
    as "your copy never arrived".
    """
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    source = (
        await client.post("/api/spaces", json={"name": "Source", "slug": "src"})
    ).json()["slug"]
    target = (
        await client.post("/api/spaces", json={"name": "Target", "slug": "tgt"})
    ).json()["slug"]

    coll = (
        await client.post(
            f"/api/spaces/{source}/collections", json={"name": "Drawings"}
        )
    ).json()["id"]
    item_id = (
        await client.post(
            f"/api/spaces/{source}/items",
            json={"item_type": "document", "data": {"title": "Plan"}},
        )
    ).json()["id"]
    await client.put(
        f"/api/items/{item_id}/collections", json={"collection_ids": [coll]}
    )
    await client.post(
        f"/api/items/{item_id}/copy",
        json={"target_slug": target, "include_attachments": False},
    )

    # The copy really is there.
    plain = await client.get(f"/api/spaces/{target}/items")
    assert len(plain.json()["items"]) == 1

    # ...and the source's folder is not a filter this space accepts.
    stale = await client.get(
        f"/api/spaces/{target}/items", params={"collection": coll}
    )
    assert stale.status_code == 404, stale.text


async def test_unknown_collection_id_is_404(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    slug = (
        await client.post("/api/spaces", json={"name": "S", "slug": "s-unknown"})
    ).json()["slug"]
    resp = await client.get(
        f"/api/spaces/{slug}/items", params={"collection": str(uuid.uuid4())}
    )
    assert resp.status_code == 404


async def test_an_inherited_collection_is_still_a_valid_filter(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The space check must not cost inheritance its folders.

    A subscriber lists the parent's items and the parent's collections
    come with them, so a collection id belonging to another space is
    legitimate here -- it just has to be a space this one inherits.
    """
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    parent = (
        await client.post(
            "/api/spaces", json={"name": "Standards", "slug": "std-src"}
        )
    ).json()["slug"]
    child = (
        await client.post(
            "/api/spaces", json={"name": "Project", "slug": "proj-sub"}
        )
    ).json()["slug"]

    coll = (
        await client.post(
            f"/api/spaces/{parent}/collections", json={"name": "Piping"}
        )
    ).json()["id"]
    item_id = (
        await client.post(
            f"/api/spaces/{parent}/items",
            json={"item_type": "document", "data": {"title": "Spec"}},
        )
    ).json()["id"]
    await client.put(
        f"/api/items/{item_id}/collections", json={"collection_ids": [coll]}
    )

    await client.patch(
        f"/api/spaces/{parent}/settings", json={"subscribable": True}
    )
    sub = await client.post(
        f"/api/spaces/{child}/inherits", json={"parent_slug": parent}
    )
    assert sub.status_code in (200, 201), sub.text

    resp = await client.get(
        f"/api/spaces/{child}/items", params={"collection": coll}
    )
    assert resp.status_code == 200, resp.text
    assert [i["id"] for i in resp.json()["items"]] == [item_id]


async def _sub(client, slug: str, name: str, parent: str | None = None) -> str:
    body: dict = {"name": name}
    if parent is not None:
        body["parent_id"] = parent
    r = await client.post(f"/api/spaces/{slug}/collections", json=body)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _doc(client, slug: str, title: str, colls: list[str]) -> str:
    item_id = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": title}},
        )
    ).json()["id"]
    r = await client.put(
        f"/api/items/{item_id}/collections", json={"collection_ids": colls}
    )
    assert r.status_code == 200, r.text
    return str(item_id)


async def test_subcollection_scope_lists_the_tree_below(
    client: AsyncClient,
) -> None:
    """The library shows a folder's own documents, then offers what is
    filed under its subcollections below them -- two listings, so this
    one reaches any depth but excludes the parent's own members."""
    slug = await _login(client)
    parent = await _sub(client, slug, "Parent")
    child = await _sub(client, slug, "Child", parent)
    grandchild = await _sub(client, slug, "Grandchild", child)
    elsewhere = await _sub(client, slug, "Unrelated")

    own = await _doc(client, slug, "Own", [parent])
    deep = await _doc(client, slug, "Deep", [grandchild])
    mid = await _doc(client, slug, "Mid", [child])
    await _doc(client, slug, "Elsewhere", [elsewhere])

    direct = await client.get(
        f"/api/spaces/{slug}/items", params={"collection": parent}
    )
    assert [i["id"] for i in direct.json()["items"]] == [own]

    subs = await client.get(
        f"/api/spaces/{slug}/items",
        params={"collection": parent, "collection_scope": "subcollections"},
    )
    assert sorted(i["id"] for i in subs.json()["items"]) == sorted([mid, deep])


async def test_subcollection_scope_does_not_repeat_an_item(
    client: AsyncClient,
) -> None:
    """Filed in two subcollections, and also in the parent.

    Without EXISTS the join would return it once per subcollection, and
    without the parent exclusion it would appear in both listings.
    """
    slug = await _login(client)
    parent = await _sub(client, slug, "Parent")
    a = await _sub(client, slug, "A", parent)
    b = await _sub(client, slug, "B", parent)

    both = await _doc(client, slug, "In both", [a, b])
    everywhere = await _doc(client, slug, "In parent too", [parent, a])

    subs = await client.get(
        f"/api/spaces/{slug}/items",
        params={"collection": parent, "collection_scope": "subcollections"},
    )
    ids = [i["id"] for i in subs.json()["items"]]
    assert ids == [both]
    assert subs.json()["total"] == 1
    assert everywhere not in ids


async def test_subcollection_scope_is_empty_without_children(
    client: AsyncClient,
) -> None:
    slug = await _login(client)
    leaf = await _sub(client, slug, "Leaf")
    await _doc(client, slug, "Only doc", [leaf])
    r = await client.get(
        f"/api/spaces/{slug}/items",
        params={"collection": leaf, "collection_scope": "subcollections"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["items"] == []


# ── One collection of an item at a time ──────────────────────────────────────


async def _memberships(client: AsyncClient, item_id: str) -> set[str]:
    r = await client.get(f"/api/items/{item_id}")
    assert r.status_code == 200, r.text
    return set(r.json()["collection_ids"])


async def _filing_events(client: AsyncClient) -> list[dict[str, Any]]:
    """Details of the item.collections audit entries, oldest first."""
    await login(client, "admin@example.com")
    r = await client.get("/api/admin/audit", params={"action": "item.collections"})
    assert r.status_code == 200, r.text
    return [e["details"] for e in reversed(r.json()["events"])]


async def test_adding_and_removing_one_collection_leaves_the_others(
    client: AsyncClient,
) -> None:
    slug = await _login(client)
    a, b, c = [await _sub(client, slug, name) for name in "ABC"]
    doc = await _doc(client, slug, "Doc", [a])
    other_doc = await _doc(client, slug, "Other", [a, b])
    # Filed in B by another client, which the next request knows nothing of.
    await client.put(
        f"/api/items/{doc}/collections", json={"collection_ids": [a, b]}
    )

    r = await client.put(f"/api/items/{doc}/collections/{c}")
    assert r.status_code == 204, r.text
    assert await _memberships(client, doc) == {a, b, c}

    r = await client.delete(f"/api/items/{doc}/collections/{a}")
    assert r.status_code == 204, r.text
    assert await _memberships(client, doc) == {b, c}
    assert await _memberships(client, other_doc) == {a, b}


async def test_repeating_an_add_or_remove_changes_and_logs_nothing(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    slug = await _login(client)
    a = await _sub(client, slug, "A")
    b = await _sub(client, slug, "B")
    doc = await _doc(client, slug, "Doc", [])

    for method, coll in [
        ("DELETE", a),  # never there
        ("PUT", a),
        ("PUT", a),
        ("PUT", b),
        ("DELETE", a),
        ("DELETE", a),
    ]:
        r = await client.request(method, f"/api/items/{doc}/collections/{coll}")
        assert r.status_code == 204, r.text
    assert await _memberships(client, doc) == {b}

    assert await _filing_events(client) == [
        {"added": ["A"], "removed": []},
        {"added": ["B"], "removed": []},
        {"added": [], "removed": ["A"]},
    ]


async def test_simultaneous_adds_of_different_collections_all_stay(
    client: AsyncClient,
) -> None:
    slug = await _login(client)
    colls = [await _sub(client, slug, f"C{n}") for n in range(4)]
    doc = await _doc(client, slug, "Doc", [])
    answers = await asyncio.gather(
        *(client.put(f"/api/items/{doc}/collections/{c}") for c in colls)
    )
    assert [r.status_code for r in answers] == [204] * 4
    assert await _memberships(client, doc) == set(colls)


async def test_adding_a_collection_another_request_is_adding(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other request's row is written but not committed, so this one
    can't see it and only meets it on the unique key."""
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    slug = await _login(client)
    coll = await _sub(client, slug, "A")
    doc = await _doc(client, slug, "Doc", [])

    async with engine.connect() as other:
        await other.execute(
            text(
                "INSERT INTO item_collections (item_id, collection_id) "
                "VALUES (:item, :coll)"
            ),
            {"item": doc, "coll": coll},
        )
        adding = asyncio.create_task(
            client.put(f"/api/items/{doc}/collections/{coll}")
        )
        done, _ = await asyncio.wait({adding}, timeout=0.5)
        assert not done, "expected to wait for the other transaction"
        await other.commit()
        r = await adding

    assert r.status_code == 204, r.text
    assert await _memberships(client, doc) == {coll}
    # The one that wrote the row logs it; this one wrote nothing.
    assert await _filing_events(client) == []


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_one_collection_routes_refuse_like_the_whole_set(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    for slug in ("one", "two"):
        r = await client.post("/api/spaces", json={"name": slug, "slug": slug})
        assert r.status_code == 201, r.text
    filed = await _sub(client, "one", "Filed")
    free = await _sub(client, "one", "Free")
    foreign = await _sub(client, "two", "Foreign")
    doc = await _doc(client, "one", "Doc", [filed])
    trashed = await _doc(client, "one", "Trashed", [filed])
    assert (await client.delete(f"/api/items/{trashed}")).status_code == 204
    # What the request would change if it were let through.
    coll = free if method == "PUT" else filed

    async def status(item_id: str, coll_id: str) -> int:
        r = await client.request(
            method, f"/api/items/{item_id}/collections/{coll_id}"
        )
        return r.status_code

    assert await status(doc, foreign) == 400
    assert await status(trashed, coll) == 404
    assert await status(str(uuid.uuid4()), coll) == 404
    assert await status(doc, str(uuid.uuid4())) == 404

    # An account exists once it has signed in, and only then can be added.
    await login(client, "viewer@example.com")
    await login(client, "admin@example.com")
    r = await client.post(
        "/api/spaces/one/members",
        json={"email": "viewer@example.com", "role": "viewer"},
    )
    assert r.status_code == 201, r.text

    await login(client, "viewer@example.com")
    assert await status(doc, coll) == 403
    await login(client, "stranger@example.com")
    assert await status(doc, coll) == 404
    await client.post("/auth/logout")
    assert await status(doc, coll) == 401

    await login(client, "admin@example.com")
    assert await _memberships(client, doc) == {filed}
    # Only the two documents' own filing.
    assert len(await _filing_events(client)) == 2
