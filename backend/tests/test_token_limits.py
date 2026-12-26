"""A narrowed API token touches nothing outside its limits, on any route.

`test_route_stays_inside_the_limits` is the guard. It takes the token
routes from the running application, not from a list kept here, and wants
a case in `CASES` for each. A case is the requests to make; for every one
of them the harness checks that

* nothing outside the limits is named in the response,
* nothing outside the limits was created, changed or deleted, and
* what should be refused is refused, and what is inside still works.

**Added a route that takes a bearer token?** Write a function that takes
the `World` and returns `Call`s aiming the route at `world.hidden_*`, plus
one with `ok=True` that stays inside, and register it with `@case`. If the
route truly cannot touch anything in a space, put it in `EXEMPT` with the
reason.

The tests below the guard pin exact status codes and results.
"""

import json
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from httpx import AsyncClient, Response
from obstore import put_async
from obstore.store import MemoryStore
from sqlalchemy import select
from starlette.routing import Match

from shelf.auth import tokens as token_auth
from shelf.db import session_factory
from shelf.main import app
from shelf.models import (
    ApiToken,
    Attachment,
    AttachmentDerivation,
    AttachmentPage,
    Collection,
    Item,
    ItemCollection,
    Space,
    SpaceInheritance,
    StandardFamily,
    StandardRevision,
    User,
)
from shelf.services import storage

SHA = "ab" * 32
NEEDLE = "needle"
LABEL = "2020"

# How a token can be narrowed. "folder" covers exactly the named folders,
# "tree" also what is nested below them.
KINDS = ("space", "folder", "tree")


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def presign(key: str, *_a: object, **_kw: object) -> str:
        return f"http://memory.invalid/{key}"

    monkeypatch.setattr(storage, "presign_upload", presign)
    monkeypatch.setattr(storage, "presign_download", presign)
    yield
    storage.reset_store()


# ── the world ─────────────────────────────────────────────────────────────


@dataclass
class World:
    """One user, whose token is narrowed to part of what they can reach.

    older space (theirs, their oldest)     folder-older: item-older
    source space (inherited, read-only)    folder-source: item-source
    main space (theirs)
        folder-top: item-top
            folder-seed: item-seed, item-trashed
                folder-nested: item-nested
        folder-spare (empty)
        folder-aside: item-aside, item-seed again
        no folder: item-loose

    A "space" token gets the main space; the other two get folder-seed
    and folder-spare. Every item has one attachment (same bytes, same
    page text) with one processed version, and is an edition of one
    standard; item-seed's is the oldest.
    """

    kind: str
    headers: dict[str, str]
    seeds: set[uuid.UUID]
    designation: str
    spaces: dict[str, uuid.UUID] = field(default_factory=dict)
    folders: dict[str, uuid.UUID] = field(default_factory=dict)
    items: dict[str, uuid.UUID] = field(default_factory=dict)
    attachments: dict[str, uuid.UUID] = field(default_factory=dict)
    visible_items: set[str] = field(default_factory=set)
    visible_folders: set[str] = field(default_factory=set)

    @property
    def hidden_items(self) -> list[uuid.UUID]:
        return [i for n, i in self.items.items() if n not in self.visible_items]

    @property
    def hidden_attachments(self) -> list[uuid.UUID]:
        return [a for n, a in self.attachments.items() if n not in self.visible_items]

    @property
    def hidden_folders(self) -> list[uuid.UUID]:
        return [f for n, f in self.folders.items() if n not in self.visible_folders]


async def build(kind: str) -> World:
    minted = token_auth.mint()
    start = datetime(2020, 1, 1, tzinfo=UTC)
    world = World(
        kind=kind,
        headers={"Authorization": f"Bearer {minted.plaintext}"},
        seeds=set(),
        # Families outlive the per-test cleanup, so each world has its own.
        designation=f"NX {uuid.uuid4()}",
    )
    async with session_factory() as db:
        user = User(email="user@example.com", display_name="User")
        other = User(email="other@example.com", display_name="Other")
        db.add_all([user, other])
        await db.flush()

        for age, (name, owner) in enumerate(
            [("older", user), ("source", other), ("main", user)]
        ):
            space = Space(
                slug=f"slug-{name}",
                name=f"space-{name}",
                owner_id=owner.id,
                subscribable=name == "source",
                created_at=start + timedelta(days=age),
            )
            db.add(space)
            await db.flush()
            world.spaces[name] = space.id
        db.add(
            SpaceInheritance(
                child_space_id=world.spaces["main"],
                parent_space_id=world.spaces["source"],
            )
        )

        for name, space_name, parent in [
            ("older", "older", None),
            ("source", "source", None),
            ("top", "main", None),
            ("spare", "main", None),
            ("aside", "main", None),
            ("seed", "main", "top"),
            ("nested", "main", "seed"),
        ]:
            folder = Collection(
                space_id=world.spaces[space_name],
                parent_id=world.folders[parent] if parent else None,
                name=f"folder-{name}",
            )
            db.add(folder)
            await db.flush()
            world.folders[name] = folder.id

        family = StandardFamily(body="NX Standards", designation=world.designation)
        db.add(family)
        await db.flush()
        for age, (name, space_name, filed_in) in enumerate(
            [
                ("seed", "main", ["seed", "aside"]),
                ("trashed", "main", ["seed"]),
                ("nested", "main", ["nested"]),
                ("top", "main", ["top"]),
                ("aside", "main", ["aside"]),
                ("loose", "main", []),
                ("source", "source", ["source"]),
                ("older", "older", ["older"]),
            ]
        ):
            item = Item(
                space_id=world.spaces[space_name],
                item_type="document",
                data={"title": f"item-{name}", "tags": ["shared"]},
                created_by=user.id,
                deleted_at=start if name == "trashed" else None,
            )
            db.add(item)
            await db.flush()
            world.items[name] = item.id
            for folder_name in filed_in:
                db.add(
                    ItemCollection(
                        item_id=item.id, collection_id=world.folders[folder_name]
                    )
                )
            # Not marked uploaded, so completing it is a visible change.
            att = Attachment(
                item_id=item.id,
                storage_key=f"key-{name}",
                filename=f"file-{name}.pdf",
                content_type="application/pdf",
                sha256=SHA,
            )
            db.add(att)
            await db.flush()
            world.attachments[name] = att.id
            # `fake_storage` is autouse, so this is the store the app uses.
            await put_async(storage.get_store(), att.storage_key, b"stored")
            db.add_all(
                [
                    AttachmentDerivation(
                        attachment_id=att.id,
                        kind="ocr",
                        storage_key=f"key-ocr-{name}",
                        parent_storage_key=f"key-{name}",
                        engine="test",
                    ),
                    AttachmentPage(
                        attachment_id=att.id,
                        page_number=1,
                        text=f"{NEEDLE} text-{name}",
                    ),
                    StandardRevision(
                        item_id=item.id,
                        family_id=family.id,
                        label=LABEL,
                        issued_on=date(2001 + age, 1, 1),
                    ),
                ]
            )

        world.seeds = {world.folders["seed"], world.folders["spare"]}
        db.add(
            ApiToken(
                user_id=user.id,
                name="limited",
                token_hash=minted.token_hash,
                prefix=minted.prefix,
                scopes=["search", "upload", "download"],
                allowed_space_ids=[str(world.spaces["main"])] if kind == "space" else None,
                allowed_collection_ids=(
                    None if kind == "space" else [str(s) for s in world.seeds]
                ),
                include_descendants=kind == "tree",
            )
        )
        await db.commit()

    world.visible_folders = {
        "space": {"top", "spare", "aside", "seed", "nested"},
        "folder": {"seed", "spare"},
        "tree": {"seed", "spare", "nested"},
    }[kind]
    world.visible_items = {
        "space": {"seed", "nested", "top", "aside", "loose"},
        "folder": {"seed"},
        "tree": {"seed", "nested"},
    }[kind]
    return world


@pytest.fixture(params=KINDS)
async def world(request: pytest.FixtureRequest, client: AsyncClient) -> World:
    return await build(request.param)


async def outside(world: World) -> dict[tuple[str, ...], tuple[Any, ...]]:
    """Every row the token must neither see nor touch, as it is now.

    Works the limits out from the rows by itself, so that what a request
    has just created is judged too.
    """
    async with session_factory() as db:

        async def rows(model: Any) -> list[Any]:
            return list((await db.execute(select(model))).scalars().all())

        spaces = await rows(Space)
        folders = await rows(Collection)
        items = await rows(Item)
        filed = await rows(ItemCollection)
        attachments = await rows(Attachment)
        derivations = await rows(AttachmentDerivation)
        revisions = await rows(StandardRevision)

    main = world.spaces["main"]
    if world.kind == "space":
        folders_in = {f.id for f in folders if f.space_id == main}
    else:
        folders_in = set(world.seeds)
        while world.kind == "tree":
            below = {f.id for f in folders if f.parent_id in folders_in}
            if below <= folders_in:
                break
            folders_in |= below
    items_in = {
        i.id
        for i in items
        if i.deleted_at is None
        and (
            i.space_id == main
            if world.kind == "space"
            else any(m.item_id == i.id and m.collection_id in folders_in for m in filed)
        )
    }
    attachments_in = {a.id for a in attachments if a.item_id in items_in}

    found: dict[tuple[str, ...], tuple[Any, ...]] = {}
    for s in spaces:
        if s.id != main:
            found["space", str(s.id)] = (s.name, s.slug)
    for f in folders:
        # Not `position`: deleting a folder closes the gap it leaves
        # among its siblings, which keeps their order.
        if f.id not in folders_in:
            found["folder", str(f.id)] = (f.name, f.space_id, f.parent_id)
    for i in items:
        if i.id not in items_in:
            found["item", str(i.id)] = (
                i.data.get("title"),
                i.space_id,
                i.item_type,
                json.dumps(i.data, sort_keys=True),
                i.deleted_at,
            )
    for m in filed:
        if m.item_id not in items_in or m.collection_id not in folders_in:
            found["membership", str(m.item_id), str(m.collection_id)] = ()
    for a in attachments:
        if a.id not in attachments_in:
            found["attachment", str(a.id)] = (
                a.filename,
                a.storage_key,
                a.item_id,
                a.uploaded_at,
                a.size_bytes,
                a.sha256,
            )
    for d in derivations:
        if d.attachment_id not in attachments_in:
            found["derivation", str(d.id)] = (d.storage_key,)
    for r in revisions:
        if r.item_id not in items_in:
            found["revision", str(r.item_id)] = (r.family_id, r.label, r.issued_on)
    return found


def markers(hidden: dict[tuple[str, ...], tuple[Any, ...]]) -> set[str]:
    """The ids and names that would give a hidden row away."""
    out: set[str] = set()
    for (table, *key), values in hidden.items():
        if table in {"membership", "revision"}:
            continue  # their ids are the item's and the folder's
        out.update(key)
        names = values[:2] if table in {"space", "attachment"} else values[:1]
        out.update(str(n) for n in names if n)
    return out


# ── the cases ─────────────────────────────────────────────────────────────


@dataclass
class Call:
    path: str
    # True: must succeed. False: must be refused. A list or a search has
    # nothing to refuse, so it is `ok` and judged by what comes back.
    ok: bool = False
    params: dict[str, Any] | None = None
    json: Any = None
    data: dict[str, Any] | None = None
    files: dict[str, Any] | None = None

    def sent(self) -> str:
        return " ".join(str(x) for x in (self.path, self.params, self.json, self.data))


RouteKey = tuple[str, str]
Case = Callable[[World], list[Call]]
CASES: dict[RouteKey, Case] = {}

# (method, path) -> why no request to it could cross a token's limits.
EXEMPT: dict[RouteKey, str] = {}

# (kind of limit, method, path) -> why a token narrowed that way can't use
# the route at all, so that its case has no call that succeeds.
NEVER_ALLOWED: dict[tuple[str, str, str], str] = {
    ("folder", "POST", "/api/v1/collections"): (
        "any new folder is outside a token that covers exactly the named ones"
    ),
}

# Token dependencies that don't act for a user, and why they are left out.
EXEMPT_DEPENDENCIES: dict[Callable[..., Any], str] = {
    token_auth.require_worker_token: (
        "worker tokens are issued by the operator, serve every user's "
        "attachments and carry no space or collection limits"
    ),
}


def case(method: str, path: str) -> Callable[[Case], Case]:
    def register(fn: Case) -> Case:
        CASES[method, path] = fn
        return fn

    return register


@case("GET", "/api/v1/spaces")
def _(w: World) -> list[Call]:
    return [Call("/api/v1/spaces", ok=True)]


@case("GET", "/api/v1/collections")
def _(w: World) -> list[Call]:
    return [Call("/api/v1/collections", ok=True)]


@case("POST", "/api/v1/collections")
def _(w: World) -> list[Call]:
    url = "/api/v1/collections"
    # A root folder is outside any collection limit, and so is one nested
    # in a folder whose subfolders the token doesn't cover.
    return [
        *(Call(url, json={"name": "new", "parent_id": str(f)}) for f in w.hidden_folders),
        Call(url, json={"name": "new", "space_slug": "slug-older"}),
        Call(url, json={"name": "new", "space_slug": "slug-source"}),
        Call(url, ok=w.kind == "space", json={"name": "new"}),
        Call(
            url,
            ok=w.kind != "folder",
            json={"name": "new", "parent_id": str(w.folders["seed"])},
        ),
    ]


@case("DELETE", "/api/v1/collections/{collection_id}")
def _(w: World) -> list[Call]:
    url = "/api/v1/collections"
    return [
        *(Call(f"{url}/{f}") for f in w.hidden_folders),
        Call(f"{url}/{w.folders['spare']}", ok=True),
        # Holds folder-nested, which only a "folder" token doesn't cover.
        *([Call(f"{url}/{w.folders['seed']}")] if w.kind == "folder" else []),
    ]


@case("PUT", "/api/v1/items/{item_id}/collections")
def _(w: World) -> list[Call]:
    def url(item: uuid.UUID) -> str:
        return f"/api/v1/items/{item}/collections"

    seed = str(w.folders["seed"])
    mine = url(w.items["seed"])
    return [
        *(Call(url(i), json={"collection_ids": [seed]}) for i in w.hidden_items),
        *(Call(mine, json={"collection_ids": [seed, str(f)]}) for f in w.hidden_folders),
        Call(mine, ok=True, json={"collection_ids": [seed]}),
        Call(mine, ok=True, json={"collection_ids": [str(w.folders["spare"])]}),
    ]


def _new_document_fields(w: World) -> list[tuple[bool, dict[str, Any]]]:
    """Where a new item may and may not go: `(allowed, fields)`."""
    seed = str(w.folders["seed"])
    return [
        *((False, {"collection_id": [str(f)]}) for f in w.hidden_folders),
        *((False, {"collection_id": [seed, str(f)]}) for f in w.hidden_folders),
        (False, {"space_slug": "slug-older"}),
        (False, {"space_slug": "slug-source"}),
        (False, {"space_slug": "slug-older", "collection_id": [str(w.folders["older"])]}),
        # In no folder: fine for a space, unreadable for a collection limit.
        (w.kind == "space", {}),
        (True, {"collection_id": [seed]}),
    ]


@case("POST", "/api/v1/upload")
def _(w: World) -> list[Call]:
    def call(ok: bool, fields: dict[str, Any]) -> Call:
        return Call(
            "/api/v1/upload",
            ok=ok,
            data=fields,
            files={"file": ("new.pdf", b"new", "application/pdf")},
        )

    return [
        *(call(False, {"item_id": str(i)}) for i in w.hidden_items),
        call(True, {"item_id": str(w.items["seed"])}),
        *(call(ok, {"title": "new", **f}) for ok, f in _new_document_fields(w)),
    ]


@case("POST", "/api/v1/uploads/register")
def _(w: World) -> list[Call]:
    def call(ok: bool, fields: dict[str, Any]) -> Call:
        body = {"filename": "new.pdf", "content_type": "application/pdf", **fields}
        return Call("/api/v1/uploads/register", ok=ok, json=body)

    return [
        *(call(False, {"item_id": str(i)}) for i in w.hidden_items),
        call(True, {"item_id": str(w.items["seed"])}),
        *(call(ok, {"title": "new", **f}) for ok, f in _new_document_fields(w)),
    ]


@case("POST", "/api/v1/uploads/{attachment_id}/complete")
def _(w: World) -> list[Call]:
    return [
        *(Call(f"/api/v1/uploads/{a}/complete") for a in w.hidden_attachments),
        Call(f"/api/v1/uploads/{w.attachments['seed']}/complete", ok=True),
    ]


@case("POST", "/api/v1/items")
def _(w: World) -> list[Call]:
    return [
        Call("/api/v1/items", ok=ok, json={"data": {"title": "new"}, **fields})
        for ok, fields in _new_document_fields(w)
    ]


@case("PATCH", "/api/v1/items/{item_id}")
def _(w: World) -> list[Call]:
    body = {"data": {"note": "changed"}, "merge": True}
    return [
        *(Call(f"/api/v1/items/{i}", json=body) for i in w.hidden_items),
        Call(f"/api/v1/items/{w.items['seed']}", ok=True, json=body),
    ]


@case("PUT", "/api/v1/items/{item_id}/revision")
def _(w: World) -> list[Call]:
    body = {"body": "NX Standards", "designation": w.designation, "label": "new"}
    return [
        *(Call(f"/api/v1/items/{i}/revision", json=body) for i in w.hidden_items),
        Call(f"/api/v1/items/{w.items['seed']}/revision", ok=True, json=body),
    ]


def _reads_an_item(suffix: str, params: dict[str, Any] | None = None) -> Case:
    def calls(w: World) -> list[Call]:
        return [
            Call(f"/api/v1/items/{i}{suffix}", params=params, ok=i not in w.hidden_items)
            for i in w.items.values()
        ]

    return calls


case("GET", "/api/v1/items/{item_id}")(_reads_an_item(""))
case("GET", "/api/v1/items/{item_id}/revisions")(_reads_an_item("/revisions"))
case("GET", "/api/v1/items/{item_id}/attachments")(_reads_an_item("/attachments"))
case("GET", "/api/v1/items/{item_id}/hits")(_reads_an_item("/hits", {"q": NEEDLE}))


@case("GET", "/api/v1/attachments/{attachment_id}/versions")
def _(w: World) -> list[Call]:
    return [
        Call(f"/api/v1/attachments/{a}/versions", ok=a not in w.hidden_attachments)
        for a in w.attachments.values()
    ]


@case("GET", "/api/v1/download/{attachment_id}")
def _(w: World) -> list[Call]:
    return [
        Call(
            f"/api/v1/download/{a}",
            ok=a not in w.hidden_attachments,
            params={"version": version},
        )
        for a in w.attachments.values()
        for version in ("original", "latest")
    ]


@case("GET", "/api/v1/attachments/resolve")
def _(w: World) -> list[Call]:
    url = "/api/v1/attachments/resolve"
    return [
        Call(url, ok=True, params={"sha256": SHA}),
        Call(url, ok=True, params={"sha256": SHA, "space": "slug-main"}),
        Call(url, params={"sha256": SHA, "space": "slug-older"}),
        Call(url, params={"sha256": SHA, "space": "slug-source"}),
    ]


@case("GET", "/api/v1/standards/resolve")
def _(w: World) -> list[Call]:
    url = "/api/v1/standards/resolve"
    edition = {"body": "NX Standards", "designation": w.designation, "label": LABEL}
    return [
        Call(url, ok=True, params=edition),
        Call(url, ok=True, params={**edition, "space": "slug-main"}),
        Call(url, params={**edition, "space": "slug-older"}),
        Call(url, params={**edition, "space": "slug-source"}),
    ]


@case("GET", "/api/v1/search")
def _(w: World) -> list[Call]:
    url = "/api/v1/search"
    return [
        Call(url, ok=True),
        Call(url, ok=True, params={"q": NEEDLE, "hits": 5}),
        Call(url, ok=True, params={"q": "item"}),
        Call(url, ok=True, params={"tag": "shared"}),
        Call(url, params={"space": "slug-older"}),
        Call(url, params={"space": ["slug-main", "slug-source"]}),
        *(
            Call(url, ok=True, params={"collection": str(f), "collection_scope": scope})
            for f in w.folders.values()
            for scope in ("direct", "subtree")
        ),
    ]


# ── the guard ─────────────────────────────────────────────────────────────


def _token_dependencies(dependant: Dependant) -> set[Callable[..., Any]]:
    """What `auth/tokens.py` provides to a route, at any depth."""
    found: set[Callable[..., Any]] = set()
    for dep in dependant.dependencies:
        if getattr(dep.call, "__module__", None) == token_auth.__name__:
            assert dep.call is not None
            found.add(dep.call)
        found |= _token_dependencies(dep)
    return found


def token_routes() -> list[RouteKey]:
    """Every route of the application that a user's token opens."""
    return sorted(
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        and _token_dependencies(route.dependant) - EXEMPT_DEPENDENCIES.keys()
        for method in route.methods
    )


def _route_of(method: str, path: str) -> str | None:
    """The path template of the route that answers this request."""
    scope = {"type": "http", "method": method, "path": path, "headers": []}
    for route in app.routes:
        if route.matches(scope)[0] is Match.FULL:
            return getattr(route, "path", None)
    return None


async def _send(client: AsyncClient, w: World, method: str, call: Call) -> Response:
    return await client.request(
        method,
        call.path,
        headers=w.headers,
        params=call.params,
        json=call.json,
        data=call.data,
        files=call.files,
    )


@pytest.mark.parametrize("key", token_routes(), ids=" ".join)
async def test_route_stays_inside_the_limits(
    client: AsyncClient, world: World, key: RouteKey
) -> None:
    method, path = key
    if key in EXEMPT:
        assert EXEMPT[key].strip(), f"{method} {path} is exempt without a reason"
        return
    if key not in CASES:
        pytest.fail(
            f"{method} {path} accepts an API token but has no case here. Add "
            f'one with @case("{method}", "{path}") in {__name__}: calls that '
            f"aim it at things outside a token's space and collection limits. "
            f"If it can't touch anything in a space, add it to EXEMPT with the "
            f"reason."
        )

    before = await outside(world)
    hidden = markers(before)
    calls = CASES[key](world)
    assert any(c.ok for c in calls) != ((world.kind, *key) in NEVER_ALLOWED), (
        "a case needs a call that works inside the limits, unless NEVER_ALLOWED"
    )
    route = next(
        r
        for r in app.routes
        if isinstance(r, APIRoute) and r.path == path and method in r.methods
    )
    takes_input = bool(
        route.dependant.path_params
        or route.dependant.query_params
        or route.dependant.body_params
    )
    if takes_input:
        assert any(m in c.sent() for c in calls for m in hidden), (
            "no call names anything outside the limits"
        )

    for call in calls:
        what = f"{method} {call.sent()}"
        assert _route_of(method, call.path) == path, f"{what} reaches another route"
        r = await _send(client, world, method, call)
        if call.ok:
            assert r.status_code < 400, f"{what}: {r.status_code} {r.text}"
        else:
            assert r.status_code in {400, 403, 404}, f"{what}: {r.status_code} {r.text}"
        answer = r.text + str(r.headers)
        leaked = {m for m in hidden if m in answer and m not in call.sent()}
        assert not leaked, f"{what} reveals {sorted(leaked)}: {answer}"
        assert await outside(world) == before, f"{what} changed something outside"


def test_no_case_is_left_over() -> None:
    """A case or exemption for a route that is gone checks nothing."""
    assert (CASES.keys() | EXEMPT.keys()) <= set(token_routes())
    assert not CASES.keys() & EXEMPT.keys()
    assert all(reason.strip() for reason in EXEMPT_DEPENDENCIES.values())


# ── exact results ─────────────────────────────────────────────────────────


@pytest.fixture
async def in_space(client: AsyncClient) -> World:
    return await build("space")


@pytest.fixture
async def in_folder(client: AsyncClient) -> World:
    return await build("folder")


@pytest.fixture
async def in_tree(client: AsyncClient) -> World:
    return await build("tree")


async def test_a_new_root_folder_goes_where_the_token_may_write(
    client: AsyncClient, in_space: World
) -> None:
    w = in_space
    url = "/api/v1/collections"
    r = await client.post(
        url, headers=w.headers, json={"name": "new", "space_slug": "slug-older"}
    )
    assert (r.status_code, r.json()["detail"]) == (404, "Space not found")

    r = await client.post(url, headers=w.headers, json={"name": "new"})
    assert r.status_code == 201, r.text
    assert r.json()["space_id"] == str(w.spaces["main"])


async def test_a_token_for_a_read_only_space_cannot_create_a_root_folder(
    client: AsyncClient, in_space: World
) -> None:
    w = in_space
    async with session_factory() as db:
        token = (await db.execute(select(ApiToken))).scalar_one()
        token.allowed_space_ids = [str(w.spaces["source"])]
        await db.commit()
    r = await client.post("/api/v1/collections", headers=w.headers, json={"name": "new"})
    assert r.status_code == 400, r.text


async def test_a_subfolder_needs_a_token_that_covers_subfolders(
    client: AsyncClient, in_folder: World
) -> None:
    w = in_folder
    body = {"name": "new", "parent_id": str(w.folders["seed"])}
    r = await client.post("/api/v1/collections", headers=w.headers, json=body)
    assert r.status_code == 403, r.text


async def test_a_new_folders_path_starts_at_the_first_visible_one(
    client: AsyncClient, in_tree: World
) -> None:
    """The same path the listing gives it."""
    w = in_tree
    body = {"name": "new", "parent_id": str(w.folders["nested"])}
    r = await client.post("/api/v1/collections", headers=w.headers, json=body)
    assert r.status_code == 201, r.text
    assert r.json()["path"] == "folder-seed / folder-nested / new"

    listed = (await client.get("/api/v1/collections", headers=w.headers)).json()
    by_name = {c["name"]: c for c in listed}
    assert by_name["new"]["path"] == r.json()["path"]
    assert by_name["folder-seed"]["parent_id"] is None
    assert by_name["folder-nested"]["parent_id"] == str(w.folders["seed"])


async def test_deleting_needs_the_whole_subtree(
    client: AsyncClient, in_folder: World
) -> None:
    w = in_folder
    url = f"/api/v1/collections/{w.folders['seed']}"
    r = await client.delete(url, headers=w.headers)
    assert r.status_code == 403, r.text
    async with session_factory() as db:
        left = set((await db.execute(select(Collection.id))).scalars().all())
    assert left == set(w.folders.values())


async def test_deleting_a_covered_subtree_still_works(
    client: AsyncClient, in_tree: World
) -> None:
    w = in_tree
    url = f"/api/v1/collections/{w.folders['seed']}"
    r = await client.delete(url, headers=w.headers)
    assert r.status_code == 204, r.text
    async with session_factory() as db:
        left = set((await db.execute(select(Collection.id))).scalars().all())
    assert left == set(w.folders.values()) - {w.folders["seed"], w.folders["nested"]}


async def test_writing_memberships_back_keeps_the_hidden_ones(
    client: AsyncClient, in_folder: World
) -> None:
    w = in_folder
    item = w.items["seed"]
    url = f"/api/v1/items/{item}"

    async def filed() -> set[uuid.UUID]:
        async with session_factory() as db:
            stmt = select(ItemCollection.collection_id).where(ItemCollection.item_id == item)
            return set((await db.execute(stmt)).scalars().all())

    seen = (await client.get(url, headers=w.headers)).json()["collection_ids"]
    assert seen == [str(w.folders["seed"])]
    r = await client.put(
        f"{url}/collections", headers=w.headers, json={"collection_ids": seen}
    )
    assert (r.status_code, r.json()) == (200, seen)
    assert await filed() == {w.folders["seed"], w.folders["aside"]}

    # Those it can see are still replaced.
    spare = str(w.folders["spare"])
    r = await client.put(
        f"{url}/collections", headers=w.headers, json={"collection_ids": [spare]}
    )
    assert (r.status_code, r.json()) == (200, [spare])
    assert await filed() == {w.folders["spare"], w.folders["aside"]}


async def test_a_new_item_needs_a_collection_when_the_token_is_limited_to_some(
    client: AsyncClient, in_folder: World
) -> None:
    r = await client.post(
        "/api/v1/items", headers=in_folder.headers, json={"data": {"title": "new"}}
    )
    assert r.status_code == 400
    assert "pass at least one collection_id" in r.json()["detail"]


async def test_the_default_space_is_one_the_collections_are_in(
    client: AsyncClient, in_folder: World
) -> None:
    """Not the user's oldest space, which has none of them."""
    r = await client.post(
        "/api/v1/items",
        headers=in_folder.headers,
        json={"collection_id": [str(in_folder.folders["seed"])]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["space_id"] == str(in_folder.spaces["main"])


async def test_revisions_are_worked_out_from_what_the_token_reads(
    client: AsyncClient, world: World
) -> None:
    w = world
    url = f"/api/v1/items/{w.items['seed']}/revisions"
    r = await client.get(url, headers=w.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert {rev["item_id"] for rev in body["revisions"]} == {
        str(w.items[n]) for n in w.visible_items
    }
    # Newest first, and the newest of these is the latest one.
    assert [rev["is_latest"] for rev in body["revisions"]] == [
        i == 0 for i in range(len(w.visible_items))
    ]
    # item-older, which no limited token here reads, is newer still.
    assert body["is_latest_known"] is False


async def test_the_newest_revision_is_known_when_the_token_reads_it(
    client: AsyncClient, in_folder: World
) -> None:
    w = in_folder
    async with session_factory() as db:
        revision = await db.get(StandardRevision, w.items["seed"])
        assert revision is not None
        revision.issued_on = date(2050, 1, 1)
        await db.commit()
    url = f"/api/v1/items/{w.items['seed']}/revisions"
    body = (await client.get(url, headers=w.headers)).json()
    assert body["is_latest_known"] is True
    assert [rev["is_latest"] for rev in body["revisions"]] == [True]


async def test_resolving_finds_exactly_what_the_token_reads(
    client: AsyncClient, world: World
) -> None:
    w = world
    expected = {str(w.items[n]) for n in w.visible_items}
    r = await client.get(
        "/api/v1/attachments/resolve", headers=w.headers, params={"sha256": SHA}
    )
    assert {a["item_id"] for a in r.json()["attachments"]} == expected
    r = await client.get(
        "/api/v1/standards/resolve",
        headers=w.headers,
        params={"body": "NX Standards", "designation": w.designation, "label": LABEL},
    )
    assert {i["item_id"] for i in r.json()["items"]} == expected


async def test_search_lists_only_the_folders_the_token_sees(
    client: AsyncClient, in_folder: World
) -> None:
    w = in_folder
    rows = (await client.get("/api/v1/search", headers=w.headers)).json()
    assert [(row["id"], row["collection_ids"]) for row in rows] == [
        (str(w.items["seed"]), [str(w.folders["seed"])])
    ]


async def test_spaces_are_those_the_limits_leave_something_in(
    client: AsyncClient, world: World
) -> None:
    rows = (await client.get("/api/v1/spaces", headers=world.headers)).json()
    assert [(s["slug"], s["writable"]) for s in rows] == [("slug-main", True)]


_BY_ID = [
    ("GET", "/api/v1/items/{item}", None),
    ("GET", "/api/v1/items/{item}/revisions", None),
    ("GET", "/api/v1/items/{item}/attachments", None),
    ("GET", "/api/v1/items/{item}/hits?q=x", None),
    ("PATCH", "/api/v1/items/{item}", {}),
    ("PUT", "/api/v1/items/{item}/collections", {"collection_ids": []}),
    (
        "PUT",
        "/api/v1/items/{item}/revision",
        {"body": "b", "designation": "d", "label": "l"},
    ),
    ("POST", "/api/v1/uploads/{attachment}/complete", None),
    ("GET", "/api/v1/attachments/{attachment}/versions", None),
    ("GET", "/api/v1/download/{attachment}", None),
    ("DELETE", "/api/v1/collections/{folder}", None),
]


@pytest.mark.parametrize("where", ["older", "source"])
@pytest.mark.parametrize(("method", "path", "body"), _BY_ID)
async def test_a_space_outside_the_limits_answers_as_if_it_did_not_exist(
    client: AsyncClient, in_space: World, where: str, method: str, path: str, body: Any
) -> None:
    """Down to the wording, and also where the user may only read: "this
    space is read-only" would confirm the id and name the space."""
    w = in_space
    real = path.format(
        item=w.items[where], attachment=w.attachments[where], folder=w.folders[where]
    )
    nowhere = uuid.uuid4()
    absent = path.format(item=nowhere, attachment=nowhere, folder=nowhere)
    a = await client.request(method, real, headers=w.headers, json=body)
    b = await client.request(method, absent, headers=w.headers, json=body)
    assert (a.status_code, a.text) == (404, b.text)
    assert b.status_code == 404
