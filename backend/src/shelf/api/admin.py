"""Instance administration.

Listing accounts, changing their instance role or display name, and
pre-provisioning one from an email address before its owner has ever
signed in.

The first routes in shelf that aren't scoped to spaces the caller owns.
Everything here is gated on `require_admin`, which is cookie-session only
— no bearer scope grants admin, so a leaked API token can't reach it.

Paths live under /api/ because the SPA catch-all in `main.py` only
declines to serve index.html for a fixed prefix tuple; a top-level
/admin/* would be swallowed by the frontend router instead of 404-ing.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.provisioning import create_user_with_personal_space
from ..auth.roles import require_admin
from ..config import settings
from ..db import get_session
from ..models import ROLE_ADMIN, AuditEvent, Space, User
from ..services import issue_reporting
from ..services.audit import AuditAction, record
from ..services.forge_client import ForgeConfigError

router = APIRouter(tags=["admin"])


class AdminUserResponse(BaseModel):
    id: str
    email: str
    display_name: str
    role: str
    created_at: str


class CreateUserRequest(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    # Defaults to the local part of the address, same as every other path
    # that mints a user. The person can't correct it themselves yet, but
    # their first OIDC login doesn't overwrite it either — so an admin
    # typing a real name here is worth the field.
    display_name: str | None = Field(default=None, max_length=200)
    # Spelled out rather than `= ROLE_USER` so the default types as the
    # Literal; same reasoning as UpdateUserRequest below.
    role: Literal["admin", "user"] = "user"


class UpdateUserRequest(BaseModel):
    """A partial update: send the fields you want changed, omit the rest.

    Both optional so the two edits are independent — neither has to
    resend the other's current value and risk clobbering it.
    """

    # Literal rather than a plain str validated in the handler: FastAPI
    # rejects anything else with a 422 that names the valid values, and
    # the constraint shows up in the OpenAPI schema. Kept in step with
    # models.ROLES and the ck_users_role CHECK.
    role: Literal["admin", "user"] | None = None
    # No `| None` meaning "clear it": display_name is NOT NULL and every
    # path that mints a user fills it, so there's nothing to clear to.
    # An omitted field leaves it alone; an empty string is a 400.
    display_name: str | None = Field(default=None, max_length=200)


def _to_response(user: User) -> AdminUserResponse:
    return AdminUserResponse(
        id=str(user.id),
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        created_at=user.created_at.isoformat(),
    )


@router.get("/api/admin/users", response_model=list[AdminUserResponse])
async def list_users(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AdminUserResponse]:
    rows = (
        await db.execute(
            select(User).order_by(User.created_at).limit(limit).offset(offset)
        )
    ).scalars().all()
    return [_to_response(u) for u in rows]


def _clean_email(raw: str) -> str:
    """Normalise and sanity-check an address typed by an admin.

    Not a full RFC 5322 parse — the point is to catch a typo before it
    becomes a row nobody can ever sign in as, not to adjudicate exotic
    addresses. Anything that survives this still has to match the
    provider's `email` claim exactly (modulo case) for the link-up on
    first login to find it.
    """
    email = raw.strip()
    local, sep, domain = email.rpartition("@")
    if not sep or not local or not domain or "." not in domain:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "That doesn't look like an email address",
        )
    if any(c.isspace() for c in email):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "An email address cannot contain spaces"
        )
    return email


@router.post(
    "/api/admin/users",
    response_model=AdminUserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_user(
    payload: CreateUserRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminUserResponse:
    """Pre-provision an account from an email address.

    Users normally appear here on their own: the OIDC callback creates
    the row the first time someone signs in (`auth/oidc.py`). Nothing is
    synced from the identity provider ahead of that, so until a new
    colleague has logged in once they don't exist to the member picker
    and can't be added to a shared space. This is the way to get them
    there first.

    The row is created with no `Identity` attached. When they do sign in,
    `upsert_user_from_claims` finds them by email — `users.email` is
    CITEXT, so case doesn't matter — and links the provider identity onto
    this row rather than making a second account. The match needs the
    provider to vouch for the address (`email_verified`, or the
    provider's `trust_email`); otherwise that sign-in is refused with
    409. It is on the address alone, so an address that doesn't match what
    the provider sends leaves a stray empty account behind; nothing
    breaks, but it's worth typing carefully.
    """
    email = _clean_email(payload.email)

    existing = (
        await db.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{existing.email} already has an account here",
        )

    display_name = (payload.display_name or "").strip() or None
    user = await create_user_with_personal_space(
        db, email=email, display_name=display_name, role=payload.role
    )
    record(
        db,
        admin,
        AuditAction.user_create,
        target_type="user",
        target_id=user.id,
        label=user.email,
        details={"role": payload.role},
    )
    await db.commit()
    await db.refresh(user)
    return _to_response(user)


@router.patch("/api/admin/users/{user_id}", response_model=AdminUserResponse)
async def update_user(
    user_id: uuid.UUID,
    payload: UpdateUserRequest,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> AdminUserResponse:
    """Change a user's role, their display name, or both.

    Nothing writes the name back to the identity provider, and a later
    sign-in won't overwrite it — `upsert_user_from_claims` reads the name
    claim only when creating the row — so a correction here sticks.

    Does *not* rename their personal space: that is theirs to rename, and
    retitling someone's library is more than fixing a spelling.
    """
    if payload.role is None and payload.display_name is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Nothing to update"
        )

    user = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    changes: dict[str, Any] = {}
    if payload.display_name is not None:
        display_name = payload.display_name.strip()
        if not display_name:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "A display name cannot be empty"
            )
        if display_name != user.display_name:
            changes["display_name"] = [user.display_name, display_name]
        user.display_name = display_name

    if payload.role is not None and user.role != payload.role:
        # Demoting the last admin would leave the instance with no way back
        # in short of SHELF_ADMIN_EMAILS + a restart, or `pixi run
        # grant-admin`. Cheap to check, and the mistake is easy to make with
        # two admins on screen and one of them yourself.
        if user.role == ROLE_ADMIN and payload.role != ROLE_ADMIN:
            admin_count = (
                await db.execute(
                    select(func.count())
                    .select_from(User)
                    .where(User.role == ROLE_ADMIN)
                )
            ).scalar_one()
            if admin_count <= 1:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Cannot demote the last remaining admin",
                )
        changes["role"] = [user.role, payload.role]
        user.role = payload.role

    if changes:
        record(
            db,
            admin,
            AuditAction.user_update,
            target_type="user",
            target_id=user.id,
            label=user.email,
            details=changes,
        )
    await db.commit()
    await db.refresh(user)
    return _to_response(user)


# ── Audit log ────────────────────────────────────────────────────────────────


class AuditEventResponse(BaseModel):
    id: str
    created_at: str
    action: str
    via: str
    actor_id: str | None
    # The account's current name when it still exists, else the email
    # captured when the event was written.
    actor_name: str | None
    actor_email: str | None
    space_id: str | None
    space_name: str | None
    target_type: str | None
    target_id: str | None
    target_label: str | None
    details: dict[str, Any] | None


class AuditPage(BaseModel):
    events: list[AuditEventResponse]
    # Pass back as `before` for the next (older) page; null at the end.
    next: str | None


def _cursor(event: AuditEvent) -> str:
    return f"{event.created_at.isoformat()}_{event.id}"


def _parse_cursor(raw: str) -> tuple[datetime, uuid.UUID]:
    try:
        stamp, _, ident = raw.rpartition("_")
        return datetime.fromisoformat(stamp), uuid.UUID(ident)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Bad cursor") from None


@router.get("/api/admin/audit/actions", response_model=list[str])
async def list_audit_actions(
    _admin: Annotated[User, Depends(require_admin)],
) -> list[str]:
    """Every action the log can hold, for the filter picker."""
    return [str(a) for a in AuditAction]


@router.get("/api/admin/audit", response_model=AuditPage)
async def list_audit_events(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: str | None = None,
    # An exact action, or a family when it ends in "." (`item.`).
    action: str | None = None,
    actor_id: uuid.UUID | None = None,
    space_id: uuid.UUID | None = None,
    target_id: uuid.UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> AuditPage:
    """Newest first, a page at a time.

    Keyset-paginated on (created_at, id) rather than by offset: the log
    only ever grows, and an offset would shift under the reader as new
    events arrive at the top.
    """
    stmt = (
        select(AuditEvent, User.display_name, Space.name)
        .outerjoin(User, User.id == AuditEvent.actor_id)
        .outerjoin(Space, Space.id == AuditEvent.space_id)
    )
    if action:
        if action.endswith("."):
            stmt = stmt.where(AuditEvent.action.startswith(action, autoescape=True))
        else:
            stmt = stmt.where(AuditEvent.action == action)
    if actor_id:
        stmt = stmt.where(AuditEvent.actor_id == actor_id)
    if space_id:
        stmt = stmt.where(AuditEvent.space_id == space_id)
    if target_id:
        stmt = stmt.where(AuditEvent.target_id == target_id)
    if since:
        stmt = stmt.where(AuditEvent.created_at >= since)
    if until:
        stmt = stmt.where(AuditEvent.created_at < until)
    if before:
        at, ident = _parse_cursor(before)
        stmt = stmt.where(
            or_(
                AuditEvent.created_at < at,
                and_(AuditEvent.created_at == at, AuditEvent.id < ident),
            )
        )
    stmt = stmt.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
    # One extra row says whether there is a next page without a count.
    rows = (await db.execute(stmt.limit(limit + 1))).all()
    more = len(rows) > limit
    rows = rows[:limit]

    events = [
        AuditEventResponse(
            id=str(e.id),
            created_at=e.created_at.isoformat(),
            action=e.action,
            via=e.via,
            actor_id=str(e.actor_id) if e.actor_id else None,
            actor_name=actor_name or e.actor_email,
            actor_email=e.actor_email,
            space_id=str(e.space_id) if e.space_id else None,
            space_name=space_name,
            target_type=e.target_type,
            target_id=str(e.target_id) if e.target_id else None,
            target_label=e.target_label,
            details=e.details,
        )
        for e, actor_name, space_name in rows
    ]
    return AuditPage(
        events=events,
        next=_cursor(rows[-1][0]) if more and rows else None,
    )


# ── Issue reporting ──────────────────────────────────────────────────────────
#
# What the panel sets: on/off, forge, base URL, repository. The token is
# not among it — it comes from SHELF_ISSUE_REPORT_TOKEN only — and no
# response says more about it than whether one is set.


class IssueReportingConfig(BaseModel):
    enabled: bool = False
    forge: Literal["github", "forgejo"] = "github"
    base_url: str = Field(default="", max_length=500)
    repository: str = Field(default="", max_length=200)


class IssueReportPostResponse(BaseModel):
    created_at: str
    action: str
    ok: bool
    fingerprint: str | None
    issue_url: str | None
    error: str | None


class IssueReportingStatus(IssueReportingConfig):
    token_configured: bool
    # Hosts a Forgejo base URL may name (SHELF_ISSUE_REPORT_ALLOWED_HOSTS),
    # so the panel can say why one is refused before it is.
    allowed_hosts: list[str]
    max_new_per_hour: int
    # Fingerprints with occurrences not yet on the tracker, and how many
    # of those last failed to post.
    pending: int
    failing: int
    posts: list[IssueReportPostResponse]


class IssueReportCheck(BaseModel):
    name: str
    ok: bool
    detail: str


class IssueReportTestResponse(BaseModel):
    ok: bool
    checks: list[IssueReportCheck]


async def _issue_reporting_status(db: AsyncSession) -> IssueReportingStatus:
    cfg = await issue_reporting.load_config(db)
    summary = await issue_reporting.status_summary(db)
    return IssueReportingStatus(
        enabled=cfg.enabled,
        forge="forgejo" if cfg.forge == "forgejo" else "github",
        base_url=cfg.base_url,
        repository=cfg.repository,
        token_configured=bool(issue_reporting.token()),
        allowed_hosts=list(settings.issue_report_allowed_hosts),
        max_new_per_hour=settings.issue_report_max_new_per_hour,
        pending=summary["pending"],
        failing=summary["failing"],
        posts=[
            IssueReportPostResponse(
                created_at=p.created_at.isoformat(),
                action=p.action,
                ok=p.ok,
                fingerprint=p.fingerprint,
                issue_url=p.issue_url,
                error=p.error,
            )
            for p in summary["posts"]
        ],
    )


def _as_config(payload: IssueReportingConfig) -> issue_reporting.ReportingConfig:
    return issue_reporting.ReportingConfig(
        enabled=payload.enabled,
        forge=payload.forge,
        base_url=payload.base_url,
        repository=payload.repository,
    )


@router.get("/api/admin/issue-reporting", response_model=IssueReportingStatus)
async def get_issue_reporting(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IssueReportingStatus:
    return await _issue_reporting_status(db)


@router.put("/api/admin/issue-reporting", response_model=IssueReportingStatus)
async def put_issue_reporting(
    payload: IssueReportingConfig,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IssueReportingStatus:
    before = await issue_reporting.load_config(db)
    try:
        saved = await issue_reporting.save_config(db, _as_config(payload))
    except ForgeConfigError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    changes = {
        k: [getattr(before, k), getattr(saved, k)]
        for k in ("enabled", "forge", "base_url", "repository")
        if getattr(before, k) != getattr(saved, k)
    }
    if changes:
        record(
            db,
            admin,
            AuditAction.issue_reporting_update,
            target_type="settings",
            label="Issue reporting",
            details=changes,
        )
    await db.commit()
    return await _issue_reporting_status(db)


@router.post("/api/admin/issue-reporting/test", response_model=IssueReportTestResponse)
async def test_issue_reporting(
    payload: IssueReportingConfig,
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> IssueReportTestResponse:
    """Check the form's values, saved or not, against the forge: can the
    server's token read the repository and write its issues? Posts
    nothing. The same host allow-list as saving applies, so the button
    can't be used to send the token anywhere saving couldn't."""
    checks = await issue_reporting.run_check(db, _as_config(payload))
    await db.commit()
    return IssueReportTestResponse(
        ok=all(c.ok for c in checks),
        checks=[IssueReportCheck(name=c.name, ok=c.ok, detail=c.detail) for c in checks],
    )
