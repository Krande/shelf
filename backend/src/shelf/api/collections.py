"""Collection (folder) CRUD + membership endpoints.

Collections form a tree inside a Space via parent_id. Items can belong
to many collections — the join table is `item_collections`. The set of
collections an item belongs to is exposed on the item response. PUT and
DELETE /api/items/{id}/collections/{collection_id} add and remove one of
them; PUT /api/items/{id}/collections replaces them all, so a caller
whose list is out of date undoes what others filed in between.

Sibling order is dense within (space_id, parent_id) — the API renumbers
on insert and move so positions always match what the rail renders.
"""

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.deps import get_current_user
from ..auth.spaces import (
    SPACE_ROLE_EDITOR,
    SPACE_ROLE_VIEWER,
    item_source_space_ids,
    require_space_role,
)
from ..db import get_session
from ..models import Collection, Item, ItemCollection, Space, User
from ..services.audit import AuditAction, item_label, record
from .profiles import clean_columns

router = APIRouter(tags=["collections"])


class CollectionCreate(BaseModel):
    name: str
    parent_id: uuid.UUID | None = None
    description: str | None = None


class CollectionUpdate(BaseModel):
    """Partial update.

    All fields are optional, but **presence** matters — using
    ``model_fields_set`` we distinguish "field not provided" from
    "field set to null". This lets the client move a collection back to
    the root (parent_id = null) without colliding with the unset case.
    """

    name: str | None = None
    description: str | None = None
    parent_id: uuid.UUID | None = None
    position: int | None = None
    # Default library columns here and below; null or [] to inherit
    # again. See api/profiles.py.
    columns: list[str] | None = None


class CollectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    space_id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    description: str | None
    columns: list[str] | None = None
    position: int
    created_at: datetime
    updated_at: datetime
    # Belongs to a space this one inherits, not to this one. Read-only:
    # it can be browsed and filtered on, but not renamed, reordered, or
    # added to from here.
    is_inherited: bool = False
    # Name of the space it belongs to. Only populated for inherited
    # rows, where the rail heads each borrowed group with it — a folder
    # called "Structural" means something different depending on whose
    # it is, and a flat merged list hides that.
    space_name: str | None = None


class ItemCollectionsUpdate(BaseModel):
    collection_ids: list[uuid.UUID]


async def _resolve_space(
    db: AsyncSession, user: User, slug: str, minimum: str = SPACE_ROLE_VIEWER
) -> Space:
    result = await db.execute(select(Space).where(Space.slug == slug))
    space = result.scalar_one_or_none()
    await require_space_role(db, space, user.id, minimum, label="Space not found")
    assert space is not None  # require_space_role raises when it isn't
    return space


async def _resolve_collection(
    db: AsyncSession,
    user: User,
    collection_id: uuid.UUID,
    minimum: str = SPACE_ROLE_VIEWER,
) -> Collection:
    coll = await db.get(Collection, collection_id)
    if coll is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Collection not found")
    space = await db.get(Space, coll.space_id)
    await require_space_role(
        db, space, user.id, minimum, label="Collection not found"
    )
    return coll


async def _resolve_item(
    db: AsyncSession,
    user: User,
    item_id: uuid.UUID,
    minimum: str = SPACE_ROLE_VIEWER,
) -> Item:
    item = await db.get(Item, item_id)
    if item is None or item.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
    space = await db.get(Space, item.space_id)
    await require_space_role(db, space, user.id, minimum, label="Item not found")
    return item


async def _siblings(
    db: AsyncSession,
    space_id: uuid.UUID,
    parent_id: uuid.UUID | None,
) -> list[Collection]:
    """All collections under ``parent_id`` in ``space_id``, in position
    order. NULL parent_id (root) is handled explicitly because ``==
    None`` in SQL does the wrong thing."""
    stmt = (
        select(Collection)
        .where(Collection.space_id == space_id)
        .order_by(Collection.position)
    )
    if parent_id is None:
        stmt = stmt.where(Collection.parent_id.is_(None))
    else:
        stmt = stmt.where(Collection.parent_id == parent_id)
    return list((await db.execute(stmt)).scalars().all())


async def lock_tree(db: AsyncSession, coll: Collection) -> None:
    """Make changes to one space's tree take turns, until commit.

    Whether a move is allowed depends on where every folder above the new
    parent is, so two moves that check at once can both pass and leave a
    loop. The second one waits here instead, and then has to look at what
    the first one left: ``coll`` was loaded before the lock and is read
    again. Load any other folder after calling this, not before.

    NO KEY, so adding rows that reference the space doesn't wait.
    """
    await db.execute(
        select(Space.id)
        .where(Space.id == coll.space_id)
        .with_for_update(key_share=True)
    )
    fresh = await db.execute(
        select(Collection)
        .where(Collection.id == coll.id)
        .execution_options(populate_existing=True)
    )
    if fresh.scalar_one_or_none() is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Collection not found")


async def _collection_name(
    db: AsyncSession, collection_id: uuid.UUID | None
) -> str | None:
    if collection_id is None:
        return None
    coll = await db.get(Collection, collection_id)
    return coll.name if coll is not None else None


async def _renumber(siblings: list[Collection]) -> None:
    """Assign dense 0..N-1 positions to the given (already-ordered) list."""
    for idx, sib in enumerate(siblings):
        if sib.position != idx:
            sib.position = idx


@router.get(
    "/api/spaces/{slug}/collections", response_model=list[CollectionResponse]
)
async def list_collections(
    slug: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[CollectionResponse]:
    """This space's folders, plus those of the spaces it inherits.

    Inheriting a space's items without its organisation leaves a project
    looking at a flat list of everything the Standards space holds, which
    is most of the value of subscribing thrown away. So the parent's
    collections come across too, flagged `is_inherited` and read-only —
    they're a filter over items already visible here, not somewhere this
    space can file things.

    Writes are unaffected: create / rename / reorder all go through
    `_resolve_collection`, which needs editor on the collection's *own*
    space and so refuses an inherited one.
    """
    space = await _resolve_space(db, user, slug)
    sources = await item_source_space_ids(db, space.id)

    # Position-only sort within a space: the client groups by parent_id
    # and the relative order within each group survives because sibling
    # positions are dense and unique per (space_id, parent_id).
    #
    # Own collections first. Positions restart at 0 in every space, so
    # interleaving them by position alone would shuffle a project's own
    # folders in among the ones it borrows.
    result = await db.execute(
        select(Collection)
        .where(Collection.space_id.in_(sources))
        .order_by(Collection.position, Collection.name)
    )
    rows = list(result.scalars().all())
    own = [c for c in rows if c.space_id == space.id]
    inherited = [c for c in rows if c.space_id != space.id]

    names: dict[uuid.UUID, str] = {}
    if inherited:
        names = {
            sid: name
            for sid, name in (
                await db.execute(
                    select(Space.id, Space.name).where(
                        Space.id.in_({c.space_id for c in inherited})
                    )
                )
            ).all()
        }

    return [
        CollectionResponse.model_validate(c).model_copy(
            update={
                "is_inherited": c.space_id != space.id,
                "space_name": names.get(c.space_id),
            }
        )
        for c in [*own, *inherited]
    ]


@router.post(
    "/api/spaces/{slug}/collections",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_collection(
    slug: str,
    payload: CollectionCreate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Collection:
    space = await _resolve_space(db, user, slug, SPACE_ROLE_EDITOR)
    if payload.parent_id is not None:
        parent = await _resolve_collection(db, user, payload.parent_id)
        if parent.space_id != space.id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Parent collection lives in a different space",
            )
    name = payload.name.strip()
    if not name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name required")
    # Append: position = current sibling count.
    sibling_count = len(await _siblings(db, space.id, payload.parent_id))
    desc = (payload.description or "").strip() or None
    coll = Collection(
        space_id=space.id,
        parent_id=payload.parent_id,
        name=name,
        description=desc,
        position=sibling_count,
    )
    db.add(coll)
    # Flush first: the audit row needs the new collection's id.
    await db.flush()
    record(
        db,
        user,
        AuditAction.collection_create,
        space_id=space.id,
        target_type="collection",
        target_id=coll.id,
        label=coll.name,
        details={"parent": await _collection_name(db, coll.parent_id)}
        if coll.parent_id
        else None,
    )
    await db.commit()
    await db.refresh(coll)
    return coll


@router.patch(
    "/api/collections/{collection_id}", response_model=CollectionResponse
)
async def update_collection(
    collection_id: uuid.UUID,
    payload: CollectionUpdate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> Collection:
    coll = await _resolve_collection(db, user, collection_id, SPACE_ROLE_EDITOR)
    provided = payload.model_fields_set
    reordering = "position" in provided and payload.position is not None
    if "parent_id" in provided or reordering:
        # Before anything is assigned: it reads the folder again.
        await lock_tree(db, coll)
    # What the audit entry says changed: old -> new for the name and the
    # parent, just the field name for long text, lists and position.
    changes: dict[str, object] = {}
    fields: list[str] = []
    old_parent_id = coll.parent_id
    old_position = coll.position

    if "name" in provided and payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Name required")
        if name != coll.name:
            changes["name"] = [coll.name, name]
        coll.name = name

    if "description" in provided:
        # Strip + treat empty as NULL so "clear" and "set to whitespace"
        # collapse to the same canonical state.
        desc = (payload.description or "").strip() or None
        if desc != coll.description:
            fields.append("description")
        coll.description = desc

    if "columns" in provided:
        columns = clean_columns(payload.columns)
        if columns != coll.columns:
            fields.append("columns")
        coll.columns = columns

    # parent_id / position handling. Both can be set independently:
    # - parent_id only → append to new parent's end.
    # - position only → reorder within current parent.
    # - both → move to position N under new parent.
    reparenting = "parent_id" in provided and payload.parent_id != coll.parent_id

    if reparenting:
        new_parent_id = payload.parent_id
        if new_parent_id is not None:
            if new_parent_id == coll.id:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "A collection cannot be its own parent",
                )
            parent = await _resolve_collection(db, user, new_parent_id)
            if parent.space_id != coll.space_id:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Parent collection lives in a different space",
                )
            # Cycle check: walk up the new parent's ancestors and refuse
            # if we land back on coll. A loop further up that coll isn't
            # part of never reaches a root, so stop where it repeats.
            ancestor: Collection | None = parent
            seen: set[uuid.UUID] = set()
            while ancestor is not None and ancestor.id not in seen:
                seen.add(ancestor.id)
                if ancestor.id == coll.id:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        "Reparenting would create a cycle",
                    )
                ancestor = (
                    await db.get(Collection, ancestor.parent_id)
                    if ancestor.parent_id is not None
                    else None
                )
    else:
        new_parent_id = coll.parent_id

    if reparenting or reordering:
        # Remove from old siblings and renumber them.
        old_siblings = [
            s
            for s in await _siblings(db, coll.space_id, coll.parent_id)
            if s.id != coll.id
        ]
        await _renumber(old_siblings)

        # Insert into new sibling list at the requested (clamped) index.
        if reparenting:
            new_siblings = await _siblings(db, coll.space_id, new_parent_id)
        else:
            new_siblings = old_siblings  # same parent — already deduped
        # `reordering` already implies a non-None position (see where it is
        # computed), but repeating the check here is what lets the type
        # narrow from int | None to int.
        if reordering and payload.position is not None:
            target = payload.position
        else:
            target = len(new_siblings)
        target = max(0, min(target, len(new_siblings)))
        coll.parent_id = new_parent_id
        new_siblings.insert(target, coll)
        await _renumber(new_siblings)

    if coll.parent_id != old_parent_id:
        # By name, so the entry still reads after a folder is deleted;
        # None is the space's root.
        changes["parent"] = [
            await _collection_name(db, old_parent_id),
            await _collection_name(db, coll.parent_id),
        ]
    elif coll.position != old_position:
        fields.append("position")
    if fields:
        changes["fields"] = fields

    if changes:
        record(
            db,
            user,
            AuditAction.collection_update,
            space_id=coll.space_id,
            target_type="collection",
            target_id=coll.id,
            label=coll.name,
            details=changes,
        )
    coll.updated_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(coll)
    return coll


@router.delete(
    "/api/collections/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_collection(
    collection_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    coll = await _resolve_collection(db, user, collection_id, SPACE_ROLE_EDITOR)
    # A move may be relying on this folder or renumbering its siblings.
    await lock_tree(db, coll)
    space_id = coll.space_id
    parent_id = coll.parent_id
    record(
        db,
        user,
        AuditAction.collection_delete,
        space_id=space_id,
        target_type="collection",
        target_id=coll.id,
        label=coll.name,
    )
    # ON DELETE CASCADE drops both the children (via parent_id) and the
    # item_collections rows; the items themselves stay put.
    await db.delete(coll)
    await db.flush()
    # Re-pack siblings so positions stay dense after the deletion.
    remaining = await _siblings(db, space_id, parent_id)
    await _renumber(remaining)
    await db.commit()


@router.put(
    "/api/items/{item_id}/collections",
    response_model=list[uuid.UUID],
)
async def set_item_collections(
    item_id: uuid.UUID,
    payload: ItemCollectionsUpdate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> list[uuid.UUID]:
    item = await _resolve_item(db, user, item_id, SPACE_ROLE_EDITOR)
    # Validate every requested collection belongs to the same space and
    # the caller can write to it. De-dup as a side effect of using a set.
    requested = set(payload.collection_ids)
    for cid in requested:
        coll = await _resolve_collection(db, user, cid, SPACE_ROLE_EDITOR)
        if coll.space_id != item.space_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Collection lives in a different space than the item",
            )

    current = set(
        (
            await db.execute(
                select(ItemCollection.collection_id).where(
                    ItemCollection.item_id == item_id
                )
            )
        ).scalars()
    )
    added, removed = requested - current, current - requested

    # Replace the set wholesale — easier to reason about than diff +
    # add/remove and the row counts stay tiny.
    await db.execute(
        delete(ItemCollection).where(ItemCollection.item_id == item_id)
    )
    for cid in requested:
        db.add(ItemCollection(item_id=item_id, collection_id=cid))
    if added or removed:
        rows = await db.execute(
            select(Collection.id, Collection.name).where(
                Collection.id.in_(added | removed)
            )
        )
        names = {coll_id: name for coll_id, name in rows.all()}
        record(
            db,
            user,
            AuditAction.item_collections,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={
                "added": sorted(names[c] for c in added if c in names),
                "removed": sorted(names[c] for c in removed if c in names),
            },
        )
    await db.commit()
    return sorted(requested)


async def _resolve_membership(
    db: AsyncSession,
    user: User,
    item_id: uuid.UUID,
    collection_id: uuid.UUID,
) -> tuple[Item, Collection]:
    """An item and a collection of its space, both writable by the user."""
    item = await _resolve_item(db, user, item_id, SPACE_ROLE_EDITOR)
    coll = await _resolve_collection(db, user, collection_id, SPACE_ROLE_EDITOR)
    if coll.space_id != item.space_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Collection lives in a different space than the item",
        )
    return item, coll


@router.put(
    "/api/items/{item_id}/collections/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def add_item_to_collection(
    item_id: uuid.UUID,
    collection_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """File the item in one more collection, whatever others it is in.
    Already being there is a success."""
    item, coll = await _resolve_membership(db, user, item_id, collection_id)
    added = await db.scalar(
        pg_insert(ItemCollection)
        .values(item_id=item.id, collection_id=coll.id)
        .on_conflict_do_nothing()
        .returning(ItemCollection.item_id)
    )
    if added is not None:
        record(
            db,
            user,
            AuditAction.item_collections,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={"added": [coll.name], "removed": []},
        )
    await db.commit()


@router.delete(
    "/api/items/{item_id}/collections/{collection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_item_from_collection(
    item_id: uuid.UUID,
    collection_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Take the item out of one collection and leave it in its others.
    Not being there is a success."""
    item, coll = await _resolve_membership(db, user, item_id, collection_id)
    removed = await db.scalar(
        delete(ItemCollection)
        .where(
            ItemCollection.item_id == item.id,
            ItemCollection.collection_id == coll.id,
        )
        .returning(ItemCollection.item_id)
    )
    if removed is not None:
        record(
            db,
            user,
            AuditAction.item_collections,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={"added": [], "removed": [coll.name]},
        )
    await db.commit()
