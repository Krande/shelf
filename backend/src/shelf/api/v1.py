"""Versioned token-auth API surface — `/api/v1/*`.

This is the curl-friendly side of Shelf: every endpoint takes
`Authorization: Bearer shelf_<token>` and respects the token's scopes
plus its optional `allowed_space_ids` / `allowed_collection_ids`. The
cookie-authenticated /api/* surface used by the SPA stays as-is.

Nothing outside those allow-lists may be returned, named, created,
changed or deleted, on any route. `tests/test_token_limits.py` holds
every route to that and fails for a new one until it has a case there.

A token acts as the user who minted it and reaches the same spaces they
do — owned, shared, and inherited — so an importer can read a subscribed
Standards space without anyone re-sharing anything to it.

Enough of the surface to run an import end-to-end without touching the
SPA: create an item with its metadata, attach a file, set the metadata
again once you've parsed it, and file it under a standard.

Why a separate prefix instead of mixing auth modes on the same paths:
the SPA depends on cookies and would silently fail closed on a Bearer
client; making the namespaces explicit keeps each path honest.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import RedirectResponse
from obstore import put_async
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ColumnElement, delete, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.spaces import (
    SPACE_ROLE_EDITOR,
    SPACE_ROLE_VIEWER,
    readable_item_space_ids,
    require_space_role,
    writable_space_ids,
)
from ..auth.tokens import TokenAuth, require_scope
from ..db import get_session
from ..models import (
    ApiToken,
    Attachment,
    AttachmentDerivation,
    AttachmentPage,
    Collection,
    Item,
    ItemCollection,
    Space,
)
from ..services import extraction, queue, resolve, storage, uploads
from ..services.audit import AuditAction, item_label, record, record_read
from ..services.storage import attachment_storage_key
from ..services.tags import has_tag, wanted_tags
from .attachments import reload_attachment, resolve_version, stored_size_or_error
from .collections import lock_tree
from .items import (
    _SNIPPET_PAD,
    ScopeQuery,
    SearchScope,
    _escape_ilike,
    _parse_search,
    lock_item,
)
from .standards import (
    LinkRevisionRequest,
    RevisionsResponse,
    item_revisions,
    revision_snapshot,
    upsert_revision,
)

router = APIRouter(tags=["v1"], prefix="/api/v1")


class ItemSummary(BaseModel):
    """Slim, token-safe view of an item; mirrors what the SPA's
    Item endpoint returns minus collection_ids (which are filtered
    by the token's scope and rebuilt below)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    space_id: uuid.UUID
    item_type: str
    data: dict[str, object]
    created_at: datetime
    updated_at: datetime
    collection_ids: list[uuid.UUID] = []


class AttachmentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    item_id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int | None
    uploaded_at: datetime | None = None
    # Null until something computes it — see the column comment. Clients
    # matching on it should treat null as "unknown", not "different".
    sha256: str | None = None


# ── helpers ───────────────────────────────────────────────────────────────


async def _resolve_owned_item(
    db: AsyncSession,
    auth: TokenAuth,
    item_id: uuid.UUID,
    minimum: str = SPACE_ROLE_VIEWER,
) -> Item:
    """A token acts as the user who minted it, so it reaches exactly the
    spaces that user can — their own, any they're a member of, and any
    those subscribe to. The token's own scopes and its space /
    collection allow-lists narrow it further."""
    item = await db.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
    await _authorize_item(db, auth, item, minimum, label="Item not found")
    return item


async def _authorize_item(
    db: AsyncSession, auth: TokenAuth, item: Item, minimum: str, *, label: str
) -> None:
    """The token's limits first, then whether the user's role is enough.

    In that order because "you need the editor role on this space" names
    the space, which only a token that covers the item may be told.
    """
    space = await _visible_space(db, auth, item.space_id, label=label)
    await _enforce_collection_scope(db, auth, item)
    await require_space_role(db, space, auth.user.id, minimum, label=label)


async def _visible_space(
    db: AsyncSession, auth: TokenAuth, space_id: uuid.UUID, *, label: str
) -> Space:
    """The space, if the user can read it and it is on the token's space
    allow-list; otherwise a 404 saying `label`.

    404 rather than 403, matching how a space with no role is treated
    everywhere else: as far as this token is concerned the space does
    not exist, and saying "it exists but you're not scoped to it" tells
    the holder of a deliberately-narrowed token something the narrowing
    was meant to withhold. `label` is what the caller says for an id
    that doesn't exist, so the wording doesn't give it away either.
    """
    allowed = auth.token.allowed_space_ids
    if allowed is not None and str(space_id) not in allowed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, label)
    space = await db.get(Space, space_id)
    await require_space_role(
        db, space, auth.user.id, SPACE_ROLE_VIEWER, label=label
    )
    assert space is not None  # require_space_role raises when it isn't
    return space


async def _token_space_ids(
    db: AsyncSession, auth: TokenAuth, *, writable: bool
) -> list[uuid.UUID]:
    """Every space this token may touch, as concrete ids.

    Two filters, in this order and never the other way round: what the
    *user* can reach, then what the *token* was narrowed to. The
    allow-list can only ever subtract — a token whose space was later
    unshared, or whose subscription was dropped, loses it on the next
    request rather than keeping a grant the user no longer has.

    A collection allow-list narrows this too: a space holding none of the
    token's collections has nothing in it for the token.

    `writable=True` excludes viewer memberships and inherited spaces
    both, since neither can be written to.
    """
    base = (
        writable_space_ids(auth.user.id)
        if writable
        else readable_item_space_ids(auth.user.id)
    )
    reachable = (
        await db.execute(select(Space.id).where(Space.id.in_(base)))
    ).scalars().all()

    permitted = set(reachable)
    if auth.token.allowed_space_ids is not None:
        permitted &= {uuid.UUID(s) for s in auth.token.allowed_space_ids}
    collections = await _effective_allowed_collection_ids(db, auth.token)
    if collections is not None:
        holding = select(Collection.space_id).where(Collection.id.in_(collections))
        permitted &= set((await db.execute(holding)).scalars().all())
    return [sid for sid in reachable if sid in permitted]


async def _effective_allowed_collection_ids(
    db: AsyncSession, token: ApiToken
) -> set[uuid.UUID] | None:
    """Resolve a token's `allowed_collection_ids` to the full set of
    collection ids it actually covers — or ``None`` for unrestricted.

    When ``include_descendants`` is on, walks the parent_id tree so a
    seed collection implicitly grants access to everything nested
    below it. The walk runs at request time (recursive CTE), which
    means collections added after mint are picked up automatically.
    """
    if not token.allowed_collection_ids:
        return None
    seeds = {uuid.UUID(c) for c in token.allowed_collection_ids}
    if not token.include_descendants:
        return seeds

    base = (
        select(Collection.id)
        .where(Collection.id.in_(seeds))
        .cte(name="allowed_descendants", recursive=True)
    )
    # UNION (not UNION ALL): collection.parent_id has no cycle check at
    # the schema level, so a stray cycle in user data would loop a
    # UNION ALL forever. UNION dedupes against accumulated rows and
    # therefore terminates on cycles.
    walk = base.union(
        select(Collection.id).where(Collection.parent_id == base.c.id)
    )
    rows = await db.execute(select(walk.c.id))
    return {row[0] for row in rows.all()}


async def _collection_subtree(
    db: AsyncSession, root: uuid.UUID
) -> set[uuid.UUID]:
    """`root` and every collection nested below it. UNION rather than
    UNION ALL for the same reason as above: it terminates on a cycle."""
    base = (
        select(Collection.id)
        .where(Collection.id == root)
        .cte(name="subtree", recursive=True)
    )
    walk = base.union(
        select(Collection.id).where(Collection.parent_id == base.c.id)
    )
    return {row[0] for row in (await db.execute(select(walk.c.id))).all()}


async def _enforce_delete_scope(
    db: AsyncSession, auth: TokenAuth, collection_id: uuid.UUID
) -> None:
    """A collection-scoped token must cover the collection and everything
    nested below it, since deleting it deletes all of that."""
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is not None and not (
        await _collection_subtree(db, collection_id) <= allowed
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Token cannot delete that collection"
        )


def _filed_in(collection_ids: set[uuid.UUID]) -> ColumnElement[bool]:
    return Item.id.in_(
        select(ItemCollection.item_id).where(
            ItemCollection.collection_id.in_(collection_ids)
        )
    )


async def _enforce_collection_scope(
    db: AsyncSession, auth: TokenAuth, item: Item
) -> None:
    """If the token is collection-scoped, the item must be a member of
    at least one of the allowed collections. If the token is
    unrestricted (`allowed_collection_ids` is NULL), this is a no-op."""
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is None:
        return
    rows = await db.execute(
        select(ItemCollection.collection_id).where(
            ItemCollection.item_id == item.id,
            ItemCollection.collection_id.in_(allowed),
        )
    )
    if rows.first() is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Token cannot access this item's collections",
        )


async def _hydrate_collection_ids(
    db: AsyncSession, auth: TokenAuth, items: list[Item]
) -> list[dict[str, object]]:
    """Items as ItemSummary rows, with collection_ids filtered to what
    the token may see."""
    if not items:
        return []
    ids = [it.id for it in items]
    stmt = select(ItemCollection.item_id, ItemCollection.collection_id).where(
        ItemCollection.item_id.in_(ids)
    )
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is not None:
        stmt = stmt.where(ItemCollection.collection_id.in_(allowed))
    rows = await db.execute(stmt)
    by_item: dict[uuid.UUID, list[uuid.UUID]] = {iid: [] for iid in ids}
    for item_id, coll_id in rows.all():
        by_item[item_id].append(coll_id)
    return [
        {
            "id": it.id,
            "space_id": it.space_id,
            "item_type": it.item_type,
            "data": it.data,
            "created_at": it.created_at,
            "updated_at": it.updated_at,
            "collection_ids": by_item.get(it.id, []),
        }
        for it in items
    ]


async def _resolve_or_create_item(
    db: AsyncSession,
    auth: TokenAuth,
    *,
    item_id: uuid.UUID | None,
    title: str | None,
    space_slug: str | None,
    collection_id: list[uuid.UUID] | None,
) -> tuple[Item, Item | None]:
    """Resolve an existing item (item_id) OR mint a new document item
    (title) honouring token's collection scope. Returns
    (item, created_item_or_None) where created_item is non-None only on
    the create path."""
    if (item_id is None) == (title is None):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Pass exactly one of `item_id` (attach to existing item) or "
            "`title` (create a new document item).",
        )

    if item_id is not None:
        item = await _resolve_owned_item(db, auth, item_id, SPACE_ROLE_EDITOR)
        return item, None

    writable = await _token_space_ids(db, auth, writable=True)
    if space_slug is not None:
        space = (
            await db.execute(
                select(Space).where(
                    Space.slug == space_slug, Space.id.in_(writable)
                )
            )
        ).scalar_one_or_none()
        if space is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Space not found")
    else:
        space = (
            await db.execute(
                select(Space)
                .where(Space.id.in_(writable))
                .order_by(Space.created_at)
            )
        ).scalars().first()
        if space is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This token can't write to any space — check its space "
                "allow-list, or sign in to the SPA once to bootstrap one",
            )

    item = Item(
        space_id=space.id,
        item_type="document",
        data={"title": (title or "Untitled").strip() or "Untitled"},
        created_by=auth.user.id,
    )
    db.add(item)
    await db.flush()

    if collection_id:
        allowed = await _effective_allowed_collection_ids(db, auth.token)
        for cid in collection_id:
            if allowed is not None and cid not in allowed:
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    f"Token cannot file items in collection {cid}",
                )
            coll = await db.get(Collection, cid)
            if coll is None or coll.space_id != space.id:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    f"Collection {cid} doesn't belong to this space",
                )
            db.add(ItemCollection(item_id=item.id, collection_id=cid))
    elif auth.token.allowed_collection_ids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Token is collection-scoped; pass at least one collection_id",
        )

    return item, item


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _audit_item_create(db: AsyncSession, auth: TokenAuth, item: Item) -> None:
    record(
        db,
        auth.user,
        AuditAction.item_create,
        space_id=item.space_id,
        target_type="item",
        target_id=item.id,
        label=item_label(item),
        details={"item_type": item.item_type},
        via="api",
    )


def _audit_upload(
    db: AsyncSession, auth: TokenAuth, item: Item, att: Attachment
) -> None:
    record(
        db,
        auth.user,
        AuditAction.attachment_upload,
        space_id=item.space_id,
        target_type="attachment",
        target_id=att.id,
        label=att.filename,
        details={"item_id": str(item.id), "size_bytes": att.size_bytes},
        via="api",
    )


# ── collections ───────────────────────────────────────────────────────────


class CollectionSummary(BaseModel):
    """List/create response for /api/v1/collections.

    `path` is the slash-joined chain of ancestor names (root → leaf),
    so a token client can resolve a collection by its human-readable
    location ("FEM / Code Aster") without walking parent_id itself.

    An ancestor outside the token's collection allow-list is left out:
    `path` starts below it, and `parent_id` is null when it is the parent.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    space_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    description: str | None
    position: int
    path: str


class CollectionCreatePayload(BaseModel):
    """Body for POST /api/v1/collections.

    Pass `parent_id` to nest under an existing collection (the space is
    inherited from the parent). To create a root collection, pass
    `space_slug` — or omit both and the oldest space the token can write
    to is used, mirroring /upload's space resolution.
    """

    name: str
    parent_id: uuid.UUID | None = None
    description: str | None = None
    space_slug: str | None = None


def _build_paths(
    collections: list[Collection],
) -> dict[uuid.UUID, str]:
    """Compute the " / "-joined ancestor chain for each collection,
    using only the in-memory list (no extra round trips). When a parent
    isn't in the list — e.g. a token-scoped client only sees descendants
    of an allowed collection — the walk stops at the missing ancestor. In
    a loop it stops before the first collection it would repeat."""
    by_id = {c.id: c for c in collections}
    paths: dict[uuid.UUID, str] = {}
    for coll in collections:
        chain: list[str] = []
        seen: set[uuid.UUID] = set()
        cursor: Collection | None = coll
        while cursor is not None and cursor.id not in seen:
            seen.add(cursor.id)
            chain.append(cursor.name)
            cursor = by_id.get(cursor.parent_id) if cursor.parent_id else None
        paths[coll.id] = " / ".join(reversed(chain))
    return paths


@router.get(
    "/collections",
    response_model=list[CollectionSummary],
    summary="List collections visible to this token",
)
async def list_collections(
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[dict[str, object]]:
    """Returns every collection across the spaces the token may read —
    owned, shared, and inherited — narrowed to the token's effective
    allow-lists (with descendants) when it is space- or
    collection-scoped. Each row carries a `path` so callers can look up
    by human-readable location instead of UUID."""
    spaces = await _token_space_ids(db, auth, writable=False)
    if not spaces:
        return []

    stmt = (
        select(Collection)
        .where(Collection.space_id.in_(spaces))
        .order_by(Collection.space_id, Collection.position, Collection.name)
    )
    rows = list((await db.execute(stmt)).scalars().all())

    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is not None:
        rows = [c for c in rows if c.id in allowed]

    paths = _build_paths(rows)
    return [
        {
            "id": c.id,
            "space_id": c.space_id,
            "parent_id": (
                c.parent_id if allowed is None or c.parent_id in allowed else None
            ),
            "name": c.name,
            "description": c.description,
            "position": c.position,
            "path": paths[c.id],
        }
        for c in rows
    ]


@router.post(
    "/collections",
    response_model=CollectionSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Create a (sub)collection",
)
async def create_collection(
    payload: CollectionCreatePayload,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    """Create a collection nested under `parent_id` (preferred) or at
    the root of `space_slug` (or the oldest space the token can write to).

    Token scope: when `allowed_collection_ids` is set, the parent must
    fall within the allowed tree and the token must include descendants —
    otherwise the new collection would be invisible to the token that
    just minted it. Root creation is refused for scoped tokens for the
    same reason."""
    name = payload.name.strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name required")

    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if payload.parent_id is not None:
        parent = await db.get(Collection, payload.parent_id)
        if parent is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "Parent collection not found"
            )
        parent_space = await _visible_space(
            db, auth, parent.space_id, label="Parent collection not found"
        )
        if allowed is not None and parent.id not in allowed:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Token cannot nest a collection under that parent",
            )
        if allowed is not None and not auth.token.include_descendants:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Token doesn't cover subcollections, so it cannot create one",
            )
        await require_space_role(db, parent_space, auth.user.id, SPACE_ROLE_EDITOR)
        parent_id = parent.id
        space_id = parent_space.id
    else:
        if auth.token.allowed_collection_ids:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Token is collection-scoped; pass parent_id (root creation "
                "would be outside the token's allow-list)",
            )
        writable = await _token_space_ids(db, auth, writable=True)
        if payload.space_slug is not None:
            space = (
                await db.execute(
                    select(Space).where(
                        Space.slug == payload.space_slug,
                        Space.id.in_(writable),
                    )
                )
            ).scalar_one_or_none()
            if space is None:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND, "Space not found"
                )
        else:
            space = (
                await db.execute(
                    select(Space)
                    .where(Space.id.in_(writable))
                    .order_by(Space.created_at)
                )
            ).scalars().first()
            if space is None:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "User has no space yet — sign in to the SPA once to bootstrap one",
                )
        parent_id = None
        space_id = space.id

    sibling_count = (
        await db.execute(
            select(Collection).where(
                Collection.space_id == space_id,
                Collection.parent_id.is_(None)
                if parent_id is None
                else Collection.parent_id == parent_id,
            )
        )
    ).scalars().all()
    desc = (payload.description or "").strip() or None
    coll = Collection(
        space_id=space_id,
        parent_id=parent_id,
        name=name,
        description=desc,
        position=len(sibling_count),
    )
    db.add(coll)
    await db.flush()
    # The parent's name, as the web route records it, so the log reads
    # the same whichever way the folder was made.
    parent_coll = await db.get(Collection, parent_id) if parent_id else None
    record(
        db,
        auth.user,
        AuditAction.collection_create,
        space_id=space_id,
        target_type="collection",
        target_id=coll.id,
        label=coll.name,
        details={"parent": parent_coll.name} if parent_coll else None,
        via="api",
    )
    await db.commit()
    await db.refresh(coll)

    # Build path from this collection up; we only need parents for the
    # response, so a small targeted walk beats reloading the whole tree.
    chain: list[str] = [coll.name]
    cursor_parent_id = coll.parent_id
    seen = {coll.id}
    while cursor_parent_id is not None and cursor_parent_id not in seen:
        seen.add(cursor_parent_id)
        ancestor = await db.get(Collection, cursor_parent_id)
        if ancestor is None or (allowed is not None and ancestor.id not in allowed):
            break
        chain.append(ancestor.name)
        cursor_parent_id = ancestor.parent_id
    path = " / ".join(reversed(chain))

    return {
        "id": coll.id,
        "space_id": coll.space_id,
        "parent_id": coll.parent_id,
        "name": coll.name,
        "description": coll.description,
        "position": coll.position,
        "path": path,
    }


@router.delete(
    "/collections/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a collection (children + memberships cascade)",
)
async def delete_collection(
    collection_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """ON DELETE CASCADE drops child collections and item_collections
    rows; items themselves stay put. Mirrors the cookie-auth delete and
    re-packs sibling positions so the rail stays dense.

    Token scope: when `allowed_collection_ids` is set, it must cover the
    collection and everything nested below it, since all of that goes."""
    coll = await db.get(Collection, collection_id)
    if coll is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Collection not found")
    space = await _visible_space(
        db, auth, coll.space_id, label="Collection not found"
    )
    # Before the role check, whose answer can name the space, and again once
    # the tree is locked: a move that committed while this waited may have put
    # a folder below this one that the token doesn't cover.
    await _enforce_delete_scope(db, auth, coll.id)
    await require_space_role(db, space, auth.user.id, SPACE_ROLE_EDITOR)

    await lock_tree(db, coll)
    await _enforce_delete_scope(db, auth, coll.id)
    space_id = coll.space_id
    parent_id = coll.parent_id
    record(
        db,
        auth.user,
        AuditAction.collection_delete,
        space_id=space_id,
        target_type="collection",
        target_id=coll.id,
        label=coll.name,
        via="api",
    )
    await db.delete(coll)
    await db.flush()

    siblings_stmt = select(Collection).where(Collection.space_id == space_id)
    if parent_id is None:
        siblings_stmt = siblings_stmt.where(Collection.parent_id.is_(None))
    else:
        siblings_stmt = siblings_stmt.where(Collection.parent_id == parent_id)
    siblings = list(
        (
            await db.execute(siblings_stmt.order_by(Collection.position))
        ).scalars().all()
    )
    for idx, sib in enumerate(siblings):
        if sib.position != idx:
            sib.position = idx
    await db.commit()


# ── item membership ───────────────────────────────────────────────────────


class ItemCollectionsPayload(BaseModel):
    collection_ids: list[uuid.UUID]


@router.put(
    "/items/{item_id}/collections",
    response_model=list[uuid.UUID],
    summary="Replace an item's collection memberships",
)
async def set_item_collections(
    item_id: uuid.UUID,
    payload: ItemCollectionsPayload,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[uuid.UUID]:
    """Wholesale replacement of the item's `item_collections` rows. All
    target collections must live in the same space as the item, and —
    when the token is collection-scoped — fall within the allow-list
    (with descendants) so the token can't fling items into folders it
    can't see. Memberships such a token can't see are left as they are,
    and aren't in the answer."""
    item = await _resolve_owned_item(db, auth, item_id, SPACE_ROLE_EDITOR)

    requested = set(payload.collection_ids)
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    for cid in requested:
        coll = await db.get(Collection, cid)
        if coll is None or coll.space_id != item.space_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Collection {cid} doesn't belong to this item's space",
            )
        if allowed is not None and cid not in allowed:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Token cannot file items in collection {cid}",
            )

    replaced = [ItemCollection.item_id == item_id]
    if allowed is not None:
        replaced.append(ItemCollection.collection_id.in_(allowed))
    current = set(
        (
            await db.execute(select(ItemCollection.collection_id).where(*replaced))
        ).scalars().all()
    )
    await db.execute(delete(ItemCollection).where(*replaced))
    for cid in requested:
        db.add(ItemCollection(item_id=item_id, collection_id=cid))
    if requested != current:
        # Names, not ids, matching the web route's entries.
        names = dict(
            (
                await db.execute(
                    select(Collection.id, Collection.name).where(
                        Collection.id.in_(requested ^ current)
                    )
                )
            ).tuples().all()
        )
        record(
            db,
            auth.user,
            AuditAction.item_collections,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={
                "added": sorted(names[c] for c in requested - current if c in names),
                "removed": sorted(
                    names[c] for c in current - requested if c in names
                ),
            },
            via="api",
        )
    await db.commit()
    return sorted(requested)


# ── upload ────────────────────────────────────────────────────────────────


class UploadResponse(BaseModel):
    """Returned by /api/v1/upload. The attachment is always present;
    `item` carries the freshly-created document item when the upload
    minted one, and is null when the caller targeted an existing item."""

    attachment: AttachmentSummary
    item: ItemSummary | None = None


@router.post(
    "/upload",
    response_model=UploadResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload a file, optionally creating a document item to hold it",
)
async def upload(
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    file: Annotated[UploadFile, File()],
    item_id: Annotated[uuid.UUID | None, Form()] = None,
    title: Annotated[str | None, Form()] = None,
    space_slug: Annotated[str | None, Form()] = None,
    collection_id: Annotated[list[uuid.UUID] | None, Form()] = None,
) -> UploadResponse:
    """Stream a file body straight into Shelf's bucket and create the
    matching attachment row.

    Two shapes:
    - **Existing item**: pass `item_id` and the file is attached to it.
    - **New document**: pass `title` (and optionally `space_slug` to
      pick a non-personal space, plus `collection_id`s to file the
      new item) and the endpoint mints a `document` item, attaches
      the file, and returns both. Useful for importers that want one
      curl per file.

    For bulk imports — anywhere the bytes shouldn't pass through the
    API — use /api/v1/uploads/register + /complete and PUT directly
    to the presigned URL. The SPA's drag-drop path at
    /api/items/{id}/attachments uses the same primitive over cookie
    auth.
    """
    item, created_item = await _resolve_or_create_item(
        db,
        auth,
        item_id=item_id,
        title=title,
        space_slug=space_slug,
        collection_id=collection_id,
    )

    att_id = uuid.uuid4()
    storage_key = attachment_storage_key(item.space_id, item.id, att_id)
    body = await file.read()
    await put_async(storage.get_store(), storage_key, body)

    att = Attachment(
        id=att_id,
        item_id=item.id,
        storage_key=storage_key,
        filename=file.filename or "upload",
        content_type=file.content_type or "application/octet-stream",
        size_bytes=len(body),
        # Free here, and authoritative: this route is the one where the
        # bytes actually pass through the API, so nothing is being taken
        # on trust. The presigned routes have to accept a client-supplied
        # value or wait for the worker.
        sha256=hashlib.sha256(body).hexdigest(),
        # Inline upload: the bytes are already in the bucket, mark
        # ready in the same transaction.
        uploaded_at=_utcnow(),
        created_by=auth.user.id,
    )
    db.add(att)
    jobs = await extraction.mark_for_processing(db, att)
    if created_item is not None:
        _audit_item_create(db, auth, created_item)
    _audit_upload(db, auth, item, att)
    await db.commit()
    await queue.dispatch(jobs)
    await db.refresh(att)
    if created_item is not None:
        await db.refresh(created_item)
        item_payload = (await _hydrate_collection_ids(db, auth, [created_item]))[0]
        return UploadResponse(
            attachment=AttachmentSummary.model_validate(att),
            item=ItemSummary.model_validate(item_payload),
        )
    return UploadResponse(attachment=AttachmentSummary.model_validate(att))


# ── direct-to-bucket: register + complete ─────────────────────────────────


class UploadRegisterPayload(BaseModel):
    """JSON body for /api/v1/uploads/register.

    Mirrors the form fields of /api/v1/upload but expressed as JSON so
    importers don't have to multipart-encode anything to get a
    presigned PUT URL.
    """

    filename: str
    content_type: str
    size_bytes: int | None = None
    item_id: uuid.UUID | None = None
    title: str | None = None
    space_slug: str | None = None
    collection_id: list[uuid.UUID] | None = None
    # Optional, and taken on trust — on this route the bytes go straight
    # from the client to the bucket, so the API has nothing to check it
    # against. Good enough for "have I pushed this file already", not
    # evidence of integrity. Leave it out and the extract worker fills it
    # in from the bytes it downloads, which is the authoritative value.
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


class UploadRegisterResponse(BaseModel):
    attachment: AttachmentSummary
    item: ItemSummary | None = None
    upload_url: str
    expires_at: datetime


@router.post(
    "/uploads/register",
    response_model=UploadRegisterResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register an attachment and get a presigned PUT URL",
)
async def uploads_register(
    payload: UploadRegisterPayload,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> UploadRegisterResponse:
    """Reserve a storage key + return a presigned PUT URL so the
    caller can upload the file body directly to Garage.

    The attachment row is created immediately with `uploaded_at = NULL`
    and is intentionally visible right away — the migration script
    needs to be able to look up the row by attachment id when it later
    calls /complete. Rows from a client that never PUTs are removed by
    the `cleanup-orphans` sweep.
    """
    item, created_item = await _resolve_or_create_item(
        db,
        auth,
        item_id=payload.item_id,
        title=payload.title,
        space_slug=payload.space_slug,
        collection_id=payload.collection_id,
    )

    att_id = uuid.uuid4()
    storage_key = attachment_storage_key(item.space_id, item.id, att_id)
    att = Attachment(
        id=att_id,
        item_id=item.id,
        storage_key=storage_key,
        filename=payload.filename,
        content_type=payload.content_type,
        size_bytes=payload.size_bytes,
        sha256=payload.sha256.lower() if payload.sha256 else None,
        uploaded_at=None,
        created_by=auth.user.id,
    )
    db.add(att)
    # Not an upload yet — the bytes haven't arrived; /complete logs that.
    # A minted item is real as of now, though.
    if created_item is not None:
        _audit_item_create(db, auth, created_item)
    await db.commit()
    await db.refresh(att)

    ttl = storage.DEFAULT_PRESIGN_TTL
    upload_url = await storage.presign_upload(storage_key, ttl)
    expires_at = _utcnow() + ttl

    if created_item is not None:
        await db.refresh(created_item)
        item_payload = (await _hydrate_collection_ids(db, auth, [created_item]))[0]
        return UploadRegisterResponse(
            attachment=AttachmentSummary.model_validate(att),
            item=ItemSummary.model_validate(item_payload),
            upload_url=upload_url,
            expires_at=expires_at,
        )
    return UploadRegisterResponse(
        attachment=AttachmentSummary.model_validate(att),
        upload_url=upload_url,
        expires_at=expires_at,
    )


@router.post(
    "/uploads/{attachment_id}/complete",
    response_model=AttachmentSummary,
    summary="Mark a registered attachment as uploaded",
)
async def uploads_complete(
    attachment_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    verify: Annotated[bool, Query()] = False,
) -> Attachment:
    """Set `uploaded_at` once the client has PUT the body to the
    presigned URL.

    Storage is asked for the object first, and the size it reports
    replaces the one given at registration. 409 when the object isn't
    there, 503 when storage can't be reached; the attachment stays
    pending in both cases, and the call can be repeated.

    Idempotent: completing an already-complete attachment is a no-op
    that doesn't ask storage. Pass `?verify=true` to check the object of
    a completed attachment as well, with the same 409 and 503.
    """
    att = await db.get(Attachment, attachment_id)
    if att is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Attachment not found"
        )
    item = await db.get(Item, att.item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Attachment not found"
        )
    await _authorize_item(
        db, auth, item, SPACE_ROLE_EDITOR, label="Attachment not found"
    )

    if att.uploaded_at is None:
        size = await stored_size_or_error(att)
        # No `.original` snapshot on this route, as for /api/v1/upload.
        await uploads.finish_upload(
            db, auth.user, att.id, size, via="api", keep_original=False
        )
        att = await reload_attachment(db, att.id)
    elif verify:
        # The bucket's size over the recorded one, in the answer only.
        att.size_bytes = await stored_size_or_error(att)
    return att


# ── items ─────────────────────────────────────────────────────────────────
#
# Until now a token could put *files* into shelf but not describe them:
# the upload path minted a `document` item carrying nothing but a title,
# and there was no way to set the rest. That makes an importer a
# two-tool job — POST the PDF here, then go and type the metadata into
# the SPA — which rather defeats the point of having a token.


class TokenSpace(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    # Whether this token may create and change content here. False for a
    # viewer membership and for anything reached by inheritance.
    writable: bool


class StandardMatch(BaseModel):
    item_id: uuid.UUID
    space_id: uuid.UUID
    label: str


class StandardResolveResponse(BaseModel):
    """Possibly empty — an edition the caller can't see isn't an error.

    A list rather than one row because the same edition legitimately
    exists in more than one space: copying puts it there on purpose, and
    a token that can read both should be told about both rather than
    handed whichever the database returned first.
    """

    items: list[StandardMatch]


class StandardRevisionSummary(BaseModel):
    """What a token gets back after filing an item under a standard."""

    item_id: uuid.UUID
    family_id: uuid.UUID
    body: str
    designation: str
    label: str


class ItemCreatePayload(BaseModel):
    """A new item and its metadata.

    `data` is the same opaque JSON blob the SPA writes, so whatever the
    item type's form would have captured goes here — for an engineering
    standard that's `standardBody`, `designation`, `edition`,
    `nationalAnnex` and the rest. Nothing validates the keys; the field
    list in the SPA is a convention, not a schema.
    """

    item_type: str = "document"
    data: dict[str, Any] = {}
    space_slug: str | None = None
    collection_id: list[uuid.UUID] | None = None


class ItemUpdatePayload(BaseModel):
    """A partial update. Omitted fields are left alone.

    `data` **replaces** the whole blob by default, matching the SPA's
    own PATCH — pass `merge: true` to set individual keys instead and
    leave the rest of the metadata standing, which is usually what a
    script enriching existing records wants. A merged key whose value is
    null is removed.
    """

    item_type: str | None = None
    data: dict[str, Any] | None = None
    merge: bool = False


@router.post(
    "/items",
    response_model=ItemSummary,
    status_code=status.HTTP_201_CREATED,
    summary="Create an item with its metadata",
)
async def create_item(
    payload: ItemCreatePayload,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    """Create an item in a space this token can write to.

    Lands in `space_slug` when given, otherwise the oldest writable
    space — the same rule the upload path uses, so a token that always
    means one space can be given a space allow-list of one and then
    never name it again. A collection-scoped token has to name at least
    one of its collections, or it couldn't read what it just created.
    """
    writable = await _token_space_ids(db, auth, writable=True)
    if payload.space_slug is not None:
        space = (
            await db.execute(
                select(Space).where(
                    Space.slug == payload.space_slug, Space.id.in_(writable)
                )
            )
        ).scalar_one_or_none()
        if space is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Space not found")
    else:
        space = (
            await db.execute(
                select(Space)
                .where(Space.id.in_(writable))
                .order_by(Space.created_at)
            )
        ).scalars().first()
        if space is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "This token can't write to any space — check its space "
                "allow-list",
            )

    item = Item(
        space_id=space.id,
        item_type=payload.item_type,
        data=payload.data,
        created_by=auth.user.id,
    )
    db.add(item)
    await db.flush()

    if payload.collection_id:
        await _link_collections(db, auth, item, payload.collection_id)
    elif auth.token.allowed_collection_ids:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Token is collection-scoped; pass at least one collection_id",
        )

    _audit_item_create(db, auth, item)
    await db.commit()
    await db.refresh(item)
    return await _item_summary(db, auth, item)


@router.patch(
    "/items/{item_id}",
    response_model=ItemSummary,
    summary="Set an item's type and metadata fields",
)
async def update_item(
    item_id: uuid.UUID,
    payload: ItemUpdatePayload,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    """Update an item this token can write to."""
    item = await _resolve_owned_item(db, auth, item_id, SPACE_ROLE_EDITOR)
    # Merging into a stale read would undo a save made at the same moment.
    await lock_item(db, item)
    old_type = item.item_type
    old_data = dict(item.data) if isinstance(item.data, dict) else {}

    if payload.item_type is not None:
        item.item_type = payload.item_type

    if payload.data is not None:
        if payload.merge:
            # dict(...) then reassign rather than mutating in place:
            # SQLAlchemy doesn't track mutation of a plain JSONB dict, so
            # an in-place update would be silently dropped on flush.
            merged = dict(item.data) if isinstance(item.data, dict) else {}
            for key, value in payload.data.items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            item.data = merged
        else:
            item.data = payload.data

    # Field names only: the values can be whole documents' worth of
    # metadata, and the item itself holds the current ones.
    new_data = item.data if isinstance(item.data, dict) else {}
    missing = object()
    fields = sorted(
        k
        for k in old_data.keys() | new_data.keys()
        if old_data.get(k, missing) != new_data.get(k, missing)
    )
    if item.item_type != old_type:
        fields.insert(0, "item_type")
    if fields:
        record(
            db,
            auth.user,
            AuditAction.item_update,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={"fields": fields},
            via="api",
        )
    await db.commit()
    await db.refresh(item)
    return await _item_summary(db, auth, item)


@router.get(
    "/items/{item_id}",
    response_model=ItemSummary,
    summary="Fetch one item with its metadata",
)
async def get_item(
    item_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    item = await _resolve_owned_item(db, auth, item_id)
    return await _item_summary(db, auth, item)


async def _item_summary(
    db: AsyncSession, auth: TokenAuth, item: Item
) -> dict[str, object]:
    """One item as ItemSummary, with collection_ids filtered to what the
    token may see — the same treatment /search gives its rows."""
    collection_ids = (
        await db.execute(
            select(ItemCollection.collection_id).where(
                ItemCollection.item_id == item.id
            )
        )
    ).scalars().all()
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is not None:
        collection_ids = [c for c in collection_ids if c in allowed]
    return {
        "id": item.id,
        "space_id": item.space_id,
        "item_type": item.item_type,
        "data": item.data,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "collection_ids": list(collection_ids),
    }


@router.put(
    "/items/{item_id}/revision",
    response_model=StandardRevisionSummary,
    summary="File an item as one edition of an engineering standard",
)
async def set_item_revision(
    item_id: uuid.UUID,
    payload: LinkRevisionRequest,
    auth: Annotated[TokenAuth, Depends(require_scope("upload"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, object]:
    """Link this item to a standard so its editions know about each other.

    Idempotent, and the family is found-or-created from (body,
    designation) matched case-insensitively — so an importer loading a
    directory of standards lands every edition of one of them in a
    single revision history without having to look anything up first.
    """
    item = await _resolve_owned_item(db, auth, item_id, SPACE_ROLE_EDITOR)
    before = await revision_snapshot(db, item.id)
    family = await upsert_revision(db, item, payload)
    if before is None or await revision_snapshot(db, item.id) != before:
        record(
            db,
            auth.user,
            AuditAction.item_revision,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={
                "body": family.body,
                "designation": family.designation,
                "revision": payload.label.strip(),
            },
            via="api",
        )
    await db.commit()
    return {
        "item_id": item.id,
        "family_id": family.id,
        "body": family.body,
        "designation": family.designation,
        "label": payload.label.strip(),
    }


@router.get(
    "/spaces",
    response_model=list[TokenSpace],
    summary="Spaces this token can reach",
)
async def list_spaces(
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[dict[str, object]]:
    """What this token can actually see, and where it can write.

    The question anyone holding a token asks first, and there was no way
    to answer it: the collection listing is empty on an instance that
    uses no collections, which made "what can I reach" look like
    "nothing". `writable` reflects the same rule uploads use, so a token
    can be checked without trial and error. A collection-scoped token is
    told only about the spaces its collections are in.
    """
    readable = await _token_space_ids(db, auth, writable=False)
    writable = set(await _token_space_ids(db, auth, writable=True))
    if not readable:
        return []
    rows = (
        await db.execute(
            select(Space).where(Space.id.in_(readable)).order_by(Space.name)
        )
    ).scalars().all()
    return [
        {
            "id": s.id,
            "slug": s.slug,
            "name": s.name,
            "writable": s.id in writable,
        }
        for s in rows
    ]


@router.get(
    "/items/{item_id}/revisions",
    response_model=RevisionsResponse,
    summary="Every edition of this item's standard",
)
async def item_revisions_v1(
    item_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RevisionsResponse:
    """The token-facing twin of the SPA's revision list.

    Needed for capturing a document profile: reading back what an item is
    an edition of is half of the round trip, and the cookie route 401s a
    bearer token. Delegates to the same handler so the two can't drift,
    then leaves out the editions this token can't read. "Latest" is the
    newest of the ones left, and `is_latest_known` is false when a newer
    one was left out.
    """
    await _resolve_owned_item(db, auth, item_id)
    found = await item_revisions(item_id, auth.user, db, space=None)

    readable = select(Item.id).where(
        Item.id.in_([uuid.UUID(r.item_id) for r in found.revisions]),
        Item.space_id.in_(await _token_space_ids(db, auth, writable=False)),
    )
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if allowed is not None:
        readable = readable.where(_filed_in(allowed))
    ids = {str(i) for i in (await db.execute(readable)).scalars().all()}

    hidden_latest = any(r.is_latest and r.item_id not in ids for r in found.revisions)
    found.revisions = [r for r in found.revisions if r.item_id in ids]
    if hidden_latest:
        found.is_latest_known = False
        # Newest first already, so the first that qualifies takes its place.
        for r in found.revisions:
            if r.issued_on is not None and not r.superseded:
                r.is_latest = True
                break
    return found


@router.get(
    "/attachments/resolve",
    response_model=resolve.AttachmentResolveResponse,
    summary="Find items carrying a file with this SHA-256",
)
async def resolve_attachment(
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    sha256: Annotated[str, Query(pattern=resolve.SHA256_PATTERN)],
    space: resolve.SpaceSlugQuery = None,
) -> resolve.AttachmentResolveResponse:
    """Content identity, for when a document has no business identity.

    A standard can be named by (body, designation, edition) and found
    that way across instances. A report or a drawing can't — and then the
    bytes are the only thing two instances can agree on. Pushing the same
    file you already hold gives the same hash on both ends, which is
    exactly the link a profile importer needs to update rather than
    duplicate.

    Scoped to what the token can read, so this answers "do *I* already
    have this file", never "does anyone". A presigned upload counts as
    soon as it declares its hash, before the bytes arrive: that is what
    stops an importer pushing the same file twice.
    """
    reachable = await resolve.narrow_to_space(
        db, await _token_space_ids(db, auth, writable=False), space
    )
    found = await resolve.attachments_by_sha256(
        db,
        reachable,
        sha256,
        completed_only=False,
        collections=await _effective_allowed_collection_ids(db, auth.token),
    )
    return resolve.AttachmentResolveResponse(attachments=found)


@router.get(
    "/standards/resolve",
    response_model=StandardResolveResponse,
    summary="Find the item that is one named edition of a standard",
)
async def resolve_standard(
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    body: Annotated[
        str, Query(min_length=1, max_length=resolve.BODY_MAX_LENGTH)
    ],
    designation: Annotated[
        str, Query(min_length=1, max_length=resolve.DESIGNATION_MAX_LENGTH)
    ],
    label: Annotated[
        str, Query(min_length=1, max_length=resolve.LABEL_MAX_LENGTH)
    ],
    space: resolve.SpaceSlugQuery = None,
) -> dict[str, object]:
    """Look an edition up by its own identity rather than by id.

    This is what makes a document profile portable. An importer authoring
    metadata against one instance and pushing it to another can't use
    item ids — they differ per instance — and it can't use the file's
    hash either, since publishers stamp per-download watermarks that
    change the bytes without changing the document. `(body, designation,
    label)` is the identity that survives both.

    Matching is case-insensitive on body and designation, the same as
    when a revision is filed. Returns an empty `items` list rather than
    404 so a caller can tell "no such edition here" from "no such route".
    An edition outside the token's allow-lists counts as not here.
    """
    reachable = await resolve.narrow_to_space(
        db, await _token_space_ids(db, auth, writable=False), space
    )
    rows = await resolve.edition_items(
        db,
        reachable,
        body,
        designation,
        label,
        collections=await _effective_allowed_collection_ids(db, auth.token),
    )
    return {
        "items": [
            {"item_id": item_id, "space_id": space_id, "label": row_label}
            for item_id, space_id, row_label in rows
        ]
    }


async def _link_collections(
    db: AsyncSession,
    auth: TokenAuth,
    item: Item,
    collection_ids: list[uuid.UUID],
) -> None:
    """Attach an item to collections, refusing any the token can't use
    or that live in a different space than the item."""
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    for cid in collection_ids:
        coll = await db.get(Collection, cid)
        if coll is None or coll.space_id != item.space_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Collection {cid} is not in this item's space",
            )
        if allowed is not None and cid not in allowed:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                f"Token is not scoped to collection {cid}",
            )
        db.add(ItemCollection(item_id=item.id, collection_id=cid))


# ── search ────────────────────────────────────────────────────────────────


class PageHit(BaseModel):
    """One PDF page whose text contains the query.

    `snippet` is plain text rather than the SPA's `<mark>` HTML: the
    callers of this surface are terminals and scripts, and making each
    of them strip tags back out is how a highlight ends up wrong.
    `highlight` is the match's [start, end) within `snippet`.
    `page_number` is 1-based, as the reader's `?page=` and a PDF
    viewer's `#page=` both expect.
    """

    attachment_id: uuid.UUID
    filename: str
    page_number: int
    snippet: str
    highlight: tuple[int, int]


class SearchResult(ItemSummary):
    """An item search row, plus its body-text hits when `?hits=` asked
    for them. Both stay null otherwise, so a caller that never asks
    sees the same shape it always has."""

    page_hits: list[PageHit] | None = None
    page_hit_count: int | None = None


def _plain_snippet(text: str, needle: str) -> tuple[str, tuple[int, int]] | None:
    """The first match of `needle` in `text` with some context either
    side, whitespace collapsed so a page's line breaks don't wreck a
    one-line result row. None when Python's case folding disagrees
    with Postgres' ILIKE on a match, which is rare and not worth a row
    with nothing to highlight."""
    idx = text.lower().find(needle.lower())
    if idx == -1:
        return None
    start = max(0, idx - _SNIPPET_PAD)
    end = min(len(text), idx + len(needle) + _SNIPPET_PAD)
    raw_pre, raw_post = text[start:idx], text[idx + len(needle) : end]

    pre = " ".join(raw_pre.split())
    # Collapsing drops the edge whitespace too; put one space back where
    # the match was separated from its neighbours, or "the load" reads
    # as "theload".
    if pre and raw_pre[-1].isspace():
        pre += " "
    if start > 0:
        pre = "…" + pre
    hit = " ".join(text[idx : idx + len(needle)].split())
    post = " ".join(raw_post.split())
    if post and raw_post[0].isspace():
        post = " " + post
    if end < len(text):
        post += "…"
    return pre + hit + post, (len(pre), len(pre) + len(hit))


async def _page_hits(
    db: AsyncSession,
    item_ids: list[uuid.UUID],
    q: str,
    *,
    per_item: int | None,
) -> dict[uuid.UUID, tuple[int, list[dict[str, object]]]]:
    """Body-text hits for many items in one query: `{item_id: (total,
    first per_item hits)}`.

    One round trip for a whole result page, rather than one per item
    the way the SPA's expand-on-click works — a terminal list shows
    every row's first hit at once, so it would otherwise ask fifty
    times per keystroke. The window functions keep the cap in Postgres,
    so a 2,000-page manual matching "the" ships three pages of text,
    not two thousand.

    Same ILIKE matcher as `_parse_search`'s fulltext scope, so an item
    listed as a body match always has at least one hit here.
    """
    if not item_ids:
        return {}
    needle = f"%{_escape_ilike(q)}%"
    order = (Attachment.created_at, Attachment.id, AttachmentPage.page_number)
    ranked = (
        select(
            Attachment.item_id,
            AttachmentPage.attachment_id,
            Attachment.filename,
            AttachmentPage.page_number,
            AttachmentPage.text,
            func.row_number()
            .over(partition_by=Attachment.item_id, order_by=order)
            .label("rn"),
            func.count().over(partition_by=Attachment.item_id).label("total"),
        )
        .join(Attachment, Attachment.id == AttachmentPage.attachment_id)
        .where(
            Attachment.item_id.in_(item_ids),
            AttachmentPage.text.ilike(needle, escape="\\"),
        )
        .subquery()
    )
    stmt = select(ranked).order_by(ranked.c.item_id, ranked.c.rn)
    if per_item is not None:
        stmt = stmt.where(ranked.c.rn <= per_item)

    out: dict[uuid.UUID, tuple[int, list[dict[str, object]]]] = {}
    for row in (await db.execute(stmt)).all():
        _, hits = out.setdefault(row.item_id, (row.total, []))
        found = _plain_snippet(row.text, q)
        if found is None:
            continue
        snippet, highlight = found
        hits.append(
            {
                "attachment_id": row.attachment_id,
                "filename": row.filename,
                "page_number": row.page_number,
                "snippet": snippet,
                "highlight": highlight,
            }
        )
    return out


@router.get("/search", response_model=list[SearchResult])
async def search(
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str | None, Query(max_length=200)] = None,
    scope: ScopeQuery = None,
    hits: Annotated[
        int,
        Query(
            ge=0,
            le=50,
            description="Attach up to this many PDF-page hits to each row.",
        ),
    ] = 0,
    tag: Annotated[list[str] | None, Query()] = None,
    space: Annotated[
        list[str] | None,
        Query(description="Only items living in these spaces (slugs; repeatable)."),
    ] = None,
    collection: Annotated[uuid.UUID | None, Query()] = None,
    collection_scope: Annotated[
        Literal["direct", "subtree"],
        Query(
            description="`subtree` includes items filed anywhere below `collection`."
        ),
    ] = "direct",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, object]]:
    """Item search across every space the token may read.

    That means the user's own spaces, the ones they're a member of, and
    the ones those subscribe to — the same set the SPA sees, because a
    token acting as a user that can't find what the user can find is a
    confusing thing to debug. Narrowed further when the token carries a
    space or collection allow-list.

    `q` and `scope` mean exactly what they mean on the landing page —
    the parsing is shared — so PDF body text is searched unless `scope`
    narrows it away, and title hits rank above body hits.

    `space` and `collection` narrow where to look, which is how the
    CLI's browser searches "in this folder": `collection_scope=subtree`
    takes in every collection below the named one as well.

    `tag` keeps items that carry the tag, whatever the case; give it more
    than once and all of them are required. A name in a `tags` list inside
    the item's own `data` counts too, matched exactly as written there.

    `hits=N` attaches each row's first N matching pages (`page_hits`)
    and how many there are in all (`page_hit_count`), in one extra query
    for the whole page of results. `/items/{id}/hits` has the rest.
    """
    # Read-only, and never touches trash.
    spaces = await _token_space_ids(db, auth, writable=False)
    if not spaces:
        return []

    stmt = select(Item).where(
        Item.space_id.in_(spaces), Item.deleted_at.is_(None)
    )
    parsed = _parse_search(q, scope)
    if parsed.matches_nothing:
        return []
    if parsed.where is not None:
        stmt = stmt.where(parsed.where)
    for name in wanted_tags(tag):
        # `data` is stored as the client sent it, so a client can keep a
        # `tags` list of its own there; that counts here as well.
        stmt = stmt.where(
            or_(
                has_tag(name, spaces),
                Item.data.cast(JSONB).contains({"tags": [name]}),
            )
        )

    if space is not None:
        wanted = {s.strip() for s in space if s.strip()}
        named = (
            await db.execute(
                select(Space.slug, Space.id).where(
                    Space.slug.in_(wanted), Space.id.in_(spaces)
                )
            )
        ).all()
        space_ids: dict[str, uuid.UUID] = {slug: sid for slug, sid in named}
        missing = sorted(wanted - space_ids.keys())
        if missing:
            # A 404, as on /api/me/items: a filter that quietly matches
            # nothing reads as "no results" and hides the typo.
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"No such space: {', '.join(missing)}"
            )
        stmt = stmt.where(Item.space_id.in_(space_ids.values()))

    # Membership is tested with IN (subquery) rather than a join, so an
    # item filed in two matching collections is still one row — a join
    # returned it twice, and the duplicate counted against `limit`.
    allowed = await _effective_allowed_collection_ids(db, auth.token)
    if collection is not None:
        # If the explicit collection isn't in the token's effective
        # allow-list (which may include descendants), the result is
        # empty by design.
        if allowed is not None and collection not in allowed:
            return []
        members: set[uuid.UUID] = (
            await _collection_subtree(db, collection)
            if collection_scope == "subtree"
            else {collection}
        )
        if allowed is not None:
            members &= allowed
        stmt = stmt.where(_filed_in(members))
    elif allowed is not None:
        # Token-scoped: items must be in at least one allowed collection.
        stmt = stmt.where(_filed_in(allowed))

    if parsed.rank is not None:
        stmt = stmt.order_by(parsed.rank, Item.updated_at.desc(), Item.id)
    else:
        stmt = stmt.order_by(Item.updated_at.desc(), Item.id)
    stmt = stmt.limit(limit).offset(offset)

    rows = (await db.execute(stmt)).scalars().unique().all()
    results = await _hydrate_collection_ids(db, auth, list(rows))

    wants_body = scope is None or SearchScope.fulltext.value in scope
    if hits and q and q.strip() and wants_body:
        found = await _page_hits(
            db, [it.id for it in rows], q.strip(), per_item=hits
        )
        for item, result in zip(rows, results, strict=True):
            total, page_hits = found.get(item.id, (0, []))
            result["page_hits"] = page_hits
            result["page_hit_count"] = total
    return results


@router.get(
    "/items/{item_id}/hits",
    response_model=list[PageHit],
    summary="Every PDF page of an item that contains the query",
)
async def item_page_hits(
    item_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
) -> list[dict[str, object]]:
    """The rest of what `/search?hits=N` cut short, for one item.

    The token twin of the SPA's `/fulltext-hits`, with plain-text
    snippets: same matcher, so the two always agree on which pages
    match.
    """
    item = await _resolve_owned_item(db, auth, item_id)
    cleaned = q.strip()
    if not cleaned:
        return []
    found = await _page_hits(db, [item.id], cleaned, per_item=None)
    return found.get(item.id, (0, []))[1]


# ── attachment listing ────────────────────────────────────────────────────


@router.get(
    "/items/{item_id}/attachments",
    response_model=list[AttachmentSummary],
    summary="List attachments on an item",
)
async def list_item_attachments(
    item_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[Attachment]:
    """Resolve an item to the attachments the caller can download.

    Pairs with ``GET /api/v1/download/{attachment_id}``: ``search``
    gives item IDs (with no attachment refs), this gives the
    per-item attachment IDs, ``download`` returns a presigned URL.
    Useful for automation that wants to fetch all of an item's
    attachments by item UUID without going through the SPA.

    Scope: ``search`` — listing is read-only metadata; the actual
    bytes still require the ``download`` scope.
    """
    item = await _resolve_owned_item(db, auth, item_id)
    rows = (
        await db.execute(
            select(Attachment)
            .where(Attachment.item_id == item.id)
            .order_by(Attachment.created_at.asc())
        )
    ).scalars().all()
    return list(rows)


# ── download ──────────────────────────────────────────────────────────────


async def _resolve_readable_attachment(
    db: AsyncSession, auth: TokenAuth, attachment_id: uuid.UUID
) -> Attachment:
    """An attachment the token may read, or a 404 that doesn't say which
    check failed."""
    att = await db.get(Attachment, attachment_id)
    if att is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    item = await db.get(Item, att.item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    await _authorize_item(
        db, auth, item, SPACE_ROLE_VIEWER, label="Attachment not found"
    )
    return att


class AttachmentVersion(BaseModel):
    """One processed copy of an attachment: an OCR pass that added a text
    layer, or an outline pass that added bookmarks."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    engine: str
    created_at: datetime


class AttachmentVersions(BaseModel):
    # The upload's name, which every version is saved under: a client
    # holding only an attachment id has nowhere else to learn it.
    filename: str
    # "original" when nothing has processed the upload yet, else the id
    # of the version `?version=latest` resolves to.
    latest: str
    versions: list[AttachmentVersion]


@router.get(
    "/attachments/{attachment_id}/versions",
    response_model=AttachmentVersions,
    summary="List an attachment's processed versions",
)
async def list_attachment_versions(
    attachment_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("search"))],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AttachmentVersions:
    """Every processed copy of one attachment, newest first.

    Shelf never rewrites an upload in place: OCR and outline passes
    each store a new copy beside it. These are what the SPA reader's
    version picker offers, and any of their ids can be passed to
    ``/download/{attachment_id}?version=``.
    """
    att = await _resolve_readable_attachment(db, auth, attachment_id)
    rows = (
        await db.execute(
            select(AttachmentDerivation)
            .where(AttachmentDerivation.attachment_id == att.id)
            .order_by(AttachmentDerivation.created_at.desc())
        )
    ).scalars().all()
    _, latest = await resolve_version(db, att, None)
    return AttachmentVersions(
        filename=att.filename,
        latest=latest,
        versions=[AttachmentVersion.model_validate(r) for r in rows],
    )


@router.get("/download/{attachment_id}")
async def download(
    attachment_id: uuid.UUID,
    auth: Annotated[TokenAuth, Depends(require_scope("download"))],
    db: Annotated[AsyncSession, Depends(get_session)],
    version: Annotated[
        str,
        Query(
            description=(
                "`original` (the default) for the bytes as uploaded; "
                "`latest` for the copy the shelf reader shows — OCR'd and "
                "bookmarked where that has run; or a version id from "
                "`/attachments/{attachment_id}/versions`."
            ),
        ),
    ] = "original",
) -> RedirectResponse:
    """302-redirects to a short-lived presigned GET on the bucket. The
    redirect saves us streaming the bytes through the API and lets
    big files travel at line rate from Garage to the caller.

    Defaults to the original rather than to what the reader shows, so
    the bytes match the attachment's `sha256` — which is what anything
    comparing files by content expects. `X-Shelf-Version` on the
    response says which version was served.
    """
    att = await _resolve_readable_attachment(db, auth, attachment_id)
    storage_key, served = await resolve_version(
        db, att, None if version == "latest" else version
    )
    url = await storage.presign_download(storage_key)
    # After every check and the presign, so only a download that is
    # actually handed out gets logged. The item is already in the
    # session's identity map from the access check.
    item = await db.get(Item, att.item_id)
    assert item is not None
    await record_read(
        db,
        auth.user,
        AuditAction.attachment_download,
        space_id=item.space_id,
        target_type="attachment",
        target_id=att.id,
        label=att.filename,
        details={"item_id": str(item.id), "version": served},
        via="api",
    )
    return RedirectResponse(
        url,
        status_code=status.HTTP_302_FOUND,
        headers={"X-Shelf-Version": served},
    )
