import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.deps import get_current_user, get_session_claims
from ..auth.session import SessionClaims
from ..auth.spaces import (
    SPACE_ROLE_OWNER,
    SPACE_ROLE_VIEWER,
    readable_item_space_ids,
    readable_space_ids,
    writable_space_ids,
)
from ..db import get_session
from ..models import Attachment, Identity, Item, Space, SpaceMembership, User
from ..services import storage, uploads

log = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


class LinkedAccount(BaseModel):
    id: str
    email: str
    display_name: str
    # OIDC providers this account has an identity with. Lets the SPA send
    # "switch user" straight to the right provider's account picker
    # instead of asking which one. Empty for dev-login users, who have no
    # identity row at all.
    idps: list[str]


class MeResponse(BaseModel):
    id: str
    email: str
    display_name: str
    role: str
    is_admin: bool
    # Every identity linked to this browser session, the active one
    # included. The SPA's account switcher renders straight from this, so
    # it doesn't need a second request to draw the menu.
    accounts: list[LinkedAccount]


class SpaceResponse(BaseModel):
    id: str
    slug: str
    name: str
    is_personal: bool
    # The caller's role in this space: viewer, editor or owner.
    role: str
    is_owner: bool
    # Only ever true in an `?include_inherited=true` listing: a space
    # reached through a subscription rather than held directly.
    is_inherited: bool = False
    # The space's profile (see api/profiles.py). Carried here so the
    # library resolves which columns to show without a request per space.
    description: str | None = None
    columns: list[str] | None = None


@router.get("/api/me", response_model=MeResponse)
async def me(
    user: Annotated[User, Depends(get_current_user)],
    claims: Annotated[SessionClaims, Depends(get_session_claims)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> MeResponse:
    # Resolve the linked ids against the database rather than trusting the
    # cookie's copy of them: a user deleted since the session was minted
    # should drop out of the menu instead of 404-ing on switch.
    rows = (
        await db.execute(select(User).where(User.id.in_(claims.account_ids)))
    ).scalars().all()
    by_id = {u.id: u for u in rows}

    # One round trip for every linked account's providers, rather than one
    # per account.
    idps_by_user: dict[uuid.UUID, list[str]] = {}
    for user_id, idp in (
        await db.execute(
            select(Identity.user_id, Identity.idp)
            .where(Identity.user_id.in_(claims.account_ids))
            .order_by(Identity.idp)
        )
    ).all():
        idps_by_user.setdefault(user_id, []).append(idp)

    accounts = [
        LinkedAccount(
            id=str(linked.id),
            email=linked.email,
            display_name=linked.display_name,
            idps=idps_by_user.get(linked.id, []),
        )
        for account_id in claims.account_ids
        if (linked := by_id.get(account_id)) is not None
    ]

    return MeResponse(
        id=str(user.id),
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        is_admin=user.is_admin,
        accounts=accounts,
    )


@router.get("/api/me/spaces", response_model=list[SpaceResponse])
async def my_spaces(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    include_inherited: Annotated[bool, Query()] = False,
) -> list[SpaceResponse]:
    """Spaces the caller can see: their own, plus any they've been added
    to. Each carries the caller's role, so the SPA can hide controls it
    knows the API would refuse.

    `include_inherited=true` also returns the spaces those subscribe to,
    flagged with `is_inherited`. Off by default and deliberately so: the
    space switcher is a list of places you can *work*, and an inherited
    space isn't one — its items already show up inside the space that
    subscribes to it. What wants the wider list is anything naming a
    space rather than moving to it, like scoping an API token.
    """
    visible = (
        readable_item_space_ids(user.id)
        if include_inherited
        else readable_space_ids(user.id)
    )
    spaces = (
        await db.execute(
            select(Space)
            .where(Space.id.in_(visible))
            .order_by(Space.created_at)
        )
    ).scalars().all()

    # One lookup for every membership rather than a role query per space.
    member_roles = {
        space_id: role
        for space_id, role in (
            await db.execute(
                select(SpaceMembership.space_id, SpaceMembership.role).where(
                    SpaceMembership.user_id == user.id
                )
            )
        ).all()
    }

    # Held directly — owned or a membership row. Anything in `spaces`
    # that isn't here arrived through a subscription, which is only
    # possible when include_inherited widened the query above.
    held = {
        sid
        for sid in (
            await db.execute(
                select(Space.id).where(Space.id.in_(readable_space_ids(user.id)))
            )
        ).scalars().all()
    }

    return [
        SpaceResponse(
            id=str(s.id),
            slug=s.slug,
            name=s.name,
            is_personal=s.slug.startswith("u-"),
            role=(
                SPACE_ROLE_OWNER
                if s.owner_id == user.id
                else member_roles.get(s.id, SPACE_ROLE_VIEWER)
            ),
            is_owner=s.owner_id == user.id,
            is_inherited=s.id not in held,
            description=s.description,
            columns=s.columns,
        )
        for s in spaces
    ]


class OrphanCleanupResult(BaseModel):
    # Pending rows without an object, removed.
    deleted: int
    # Pending rows whose object had arrived, now completed.
    finished: int


# Storage lookups the clean-up runs at once.
_CLEANUP_LOOKUPS = 8


@router.post(
    "/api/me/attachments/cleanup-orphans",
    response_model=OrphanCleanupResult,
)
async def cleanup_orphan_attachments(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    older_than_minutes: Annotated[int, Query(ge=1, le=24 * 60)] = 60,
) -> OrphanCleanupResult:
    """Settle attachment rows still pending (uploaded_at NULL) on items
    in spaces the caller can write to.

    Pending rows happen when a client goes away between /register and
    PUT, or between PUT and /complete. Storage is asked about each: when
    the object is there the upload is finished as /complete would (a PUT
    is atomic, so an object that exists is whole), when it is missing the
    row is deleted. A row storage gives no answer for is left alone.

    `older_than_minutes` (default 60) protects in-flight uploads from
    getting reaped mid-PUT.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=older_than_minutes)
    rows = (
        await db.execute(
            select(Attachment.id, Attachment.storage_key)
            .join(Item, Item.id == Attachment.item_id)
            .join(Space, Space.id == Item.space_id)
            .where(
                # Writable: this deletes rows, so a viewer membership must
                # not pull another space's orphans into the sweep.
                Space.id.in_(writable_space_ids(user.id)),
                Attachment.uploaded_at.is_(None),
                Attachment.created_at < cutoff,
            )
        )
    ).all()
    # Ends the read, so no transaction stays open during the lookups.
    await db.commit()

    slots = asyncio.Semaphore(_CLEANUP_LOOKUPS)

    async def look_up(key: str) -> int | None | storage.StorageUnavailableError:
        async with slots:
            try:
                return await storage.stored_size(key)
            except storage.StorageUnavailableError as e:
                log.warning("clean-up: no answer about %s: %s", key, e)
                return e

    sizes = await asyncio.gather(*(look_up(key) for _, key in rows))

    finished = 0
    missing: list[uuid.UUID] = []
    for (attachment_id, _), size in zip(rows, sizes, strict=True):
        if size is None:
            missing.append(attachment_id)
        elif isinstance(size, int):
            finished += await uploads.finish_upload(db, user, attachment_id, size)

    # Still pending is checked again by the DELETE itself: a row completed
    # since the query must keep its place and its object.
    gone = (
        await db.execute(
            delete(Attachment)
            .where(Attachment.id.in_(missing), Attachment.uploaded_at.is_(None))
            .returning(Attachment.storage_key)
            .execution_options(synchronize_session=False)
        )
    ).scalars().all()
    await db.commit()
    # For a PUT that landed after the lookup; normally there is nothing.
    await storage.delete_objects(gone)
    return OrphanCleanupResult(deleted=len(gone), finished=finished)
