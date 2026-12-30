"""Item CRUD endpoints.

List / create / get / update / soft-delete / restore /
permanent-delete. Permissions come from the caller's role in the item's
space: viewer reads, editor writes (see auth/spaces.py).

A space's listing covers its own items *and* the items of every space it
inherits, which is what makes a project space show the standards it
subscribes to without holding a copy. Inherited rows are read-only —
`require_space_role` refuses the writes — and carry `is_inherited` so the
SPA can say where they came from. Writes still address one space: a
create lands in the space named in the URL, never in an inherited one.

`/api/me/items` is the other way to read: one search across every space
the caller can reach, for the landing page, where the question is "where
is that document" rather than "what is in this library". Both share
`_parse_search`, so a query means the same thing in either.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import ColumnElement, Select, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.types import String

from ..auth.deps import get_current_user
from ..auth.spaces import (
    SPACE_ROLE_EDITOR,
    SPACE_ROLE_VIEWER,
    item_source_space_ids,
    readable_item_space_ids,
    require_space_role,
)
from ..db import get_session
from ..models import (
    Attachment,
    AttachmentPage,
    Collection,
    Item,
    ItemCollection,
    ItemTag,
    Space,
    StandardRevision,
    Tag,
    User,
)
from ..services import storage
from ..services.audit import AuditAction, item_label, record
from ..services.edit_merge import merge_edit
from ..services.pins import effective_pins

router = APIRouter(tags=["items"])


async def user_names(
    db: AsyncSession, user_ids: Any
) -> dict[uuid.UUID, str]:
    """Current display names for a set of user ids, in one query."""
    wanted = {uid for uid in user_ids if uid is not None}
    if not wanted:
        return {}
    rows = await db.execute(
        select(User.id, User.display_name).where(User.id.in_(wanted))
    )
    return {uid: name for uid, name in rows.all()}


def _escape_ilike(s: str) -> str:
    """Quote LIKE/ILIKE wildcard chars so a user-supplied query is
    treated as a literal substring. Backslash is the escape char we
    pass via `escape="\\\\"` at call sites; chosen because it's not
    one of LIKE's metacharacters and keeps the SQL readable."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Snippet rendering window for fulltext hits. ~60 chars on each side
# of the match keeps the snippet readable on the LibraryPage row
# without truncating short pages mid-sentence.
_SNIPPET_PAD = 60
_SNIPPET_MAX_PER_PAGE = 1


def _build_snippet(text: str, needle: str) -> str | None:
    """Return an HTML-safe snippet of `text` with the first match of
    `needle` (case-insensitive) wrapped in `<mark>…</mark>`. Other
    HTML metacharacters are escaped so we can safely render via
    dangerouslySetInnerHTML on the client."""
    from html import escape as html_escape

    if not needle:
        return None
    lower = text.lower()
    idx = lower.find(needle.lower())
    if idx == -1:
        return None
    start = max(0, idx - _SNIPPET_PAD)
    end = min(len(text), idx + len(needle) + _SNIPPET_PAD)
    pre = ("…" if start > 0 else "") + html_escape(text[start:idx])
    hit = html_escape(text[idx : idx + len(needle)])
    post = html_escape(text[idx + len(needle) : end]) + (
        "…" if end < len(text) else ""
    )
    # Collapse whitespace so multi-line PDF text wraps as a single
    # readable line in the result row.
    pre = " ".join(pre.split())
    post = " ".join(post.split())
    return f"{pre} <mark>{hit}</mark> {post}".strip()


class ItemCreate(BaseModel):
    item_type: str
    data: dict[str, Any] = {}


class ItemBase(BaseModel):
    """An item's fields as the client loaded them."""

    item_type: str
    data: dict[str, Any]


class ItemUpdate(BaseModel):
    """`data` replaces the whole metadata. With `base`, only what differs
    between the two is written, and a field somebody else has changed
    since is answered with 409 (see ItemConflict)."""

    item_type: str | None = None
    data: dict[str, Any] | None = None
    base: ItemBase | None = None


class ItemConflict(BaseModel):
    """Nothing was saved. `current` holds what the fields in `fields` are
    now; a field missing from `current.data` has been removed."""

    detail: str
    fields: list[str]
    current: ItemBase


class ItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    space_id: uuid.UUID
    item_type: str
    data: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    collection_ids: list[uuid.UUID] = []
    tag_ids: list[uuid.UUID] = []
    # True when this row reached the listing through an inheritance link
    # rather than living in the space that was asked for. Read-only here;
    # `space_id` says where it actually lives.
    is_inherited: bool = False
    # Who created the item, and their display name as it is now.
    created_by: uuid.UUID | None = None
    created_by_name: str | None = None


class ListItemsResponse(BaseModel):
    """Paginated items response. ``total`` is the count for the
    current filter set across the whole space — independent of the
    requested page — so the SPA can render "X items" without having
    to fetch every page just to count them."""

    items: list[ItemResponse]
    total: int


def _descendant_collection_ids(
    collection_id: uuid.UUID,
) -> Select[tuple[uuid.UUID]]:
    """Every collection below this one, to any depth.

    A recursive CTE rather than a walk in Python: the depth is unbounded
    and a nested tree would otherwise cost a round trip per level. UNION
    rather than UNION ALL: nothing in the schema rules out a cycle, and
    only dropping the rows already found makes the query end on one.
    """
    top = (
        select(Collection.id.label("id"))
        .where(Collection.parent_id == collection_id)
        .cte("descendant_collections", recursive=True)
    )
    child = aliased(Collection)
    top = top.union(
        select(child.id).join(top, child.parent_id == top.c.id)
    )
    return select(top.c.id)


async def _attach_collection_ids(
    db: AsyncSession, items: list[Item], *, home_space_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """Hydrate items with their collection_ids and tag_ids in two
    single queries (one per join). Returning bare ORM rows would force
    the response_model to figure out the joins lazily; we emit dicts
    so FastAPI can serialise without issuing an N+1.

    `home_space_id` is the space the caller asked about, when they asked
    about one. Anything living elsewhere came in through an inheritance
    link and is flagged. Omitted for the single-item routes, which are
    addressed by item id and have no "here" to be inherited into.
    """
    if not items:
        return []
    ids = [it.id for it in items]
    coll_rows = await db.execute(
        select(ItemCollection.item_id, ItemCollection.collection_id).where(
            ItemCollection.item_id.in_(ids)
        )
    )
    coll_by_item: dict[uuid.UUID, list[uuid.UUID]] = {iid: [] for iid in ids}
    for item_id, coll_id in coll_rows.all():
        coll_by_item[item_id].append(coll_id)
    tag_rows = await db.execute(
        select(ItemTag.item_id, ItemTag.tag_id).where(ItemTag.item_id.in_(ids))
    )
    tag_by_item: dict[uuid.UUID, list[uuid.UUID]] = {iid: [] for iid in ids}
    for item_id, tag_id in tag_rows.all():
        tag_by_item[item_id].append(tag_id)
    names = await user_names(db, (it.created_by for it in items))
    return [
        {
            "id": it.id,
            "space_id": it.space_id,
            "item_type": it.item_type,
            "data": it.data,
            "created_at": it.created_at,
            "updated_at": it.updated_at,
            "deleted_at": it.deleted_at,
            "collection_ids": coll_by_item.get(it.id, []),
            "tag_ids": tag_by_item.get(it.id, []),
            "is_inherited": home_space_id is not None
            and it.space_id != home_space_id,
            "created_by": it.created_by,
            "created_by_name": names.get(it.created_by)
            if it.created_by is not None
            else None,
        }
        for it in items
    ]


class ItemStatus(StrEnum):
    active = "active"
    trashed = "trashed"
    all = "all"


class ItemSort(StrEnum):
    # Trailing underscores on the Python names dodge collisions with
    # `str.title()` and `type` (a builtin) — the wire values stay
    # "title" and "type" so the query string is unaffected.
    updated = "updated"
    created = "created"
    title_ = "title"
    type_ = "type"


class SortDirection(StrEnum):
    asc = "asc"
    desc = "desc"


class CollectionScope(StrEnum):
    """Which side of a collection's tree `collection=` selects.

    A collection's own documents and the ones filed under its
    subcollections are two separate listings, not one merged tree: the
    library shows the first and offers the second below it, so each is
    fetched on its own and the two never double-count an item that is
    in both.
    """

    direct = "direct"
    subcollections = "subcollections"


class RevisionFilter(StrEnum):
    """What to do with standards this space has pinned a revision of.

    `pinned` (the default) shows the chosen revision and hides its
    siblings — a project library that answers "which edition do we build
    to" rather than listing five. `all` reveals them again. Standards the
    space has no pin for are unaffected either way, as are items that
    aren't revisions of anything, and items in the trash. A pin whose own
    document can't be shown here (see `services/pins.py`) hides nothing.
    """

    pinned = "pinned"
    all = "all"


class SearchScope(StrEnum):
    """Fields searchable via ?q=. The default (no `scope=` param) is
    every value below — passing one or more `scope=` values narrows
    the `q` match to just those.

    `title_` is suffixed to dodge the `str.title()` shadow; the wire
    value stays "title".

    `fulltext` matches the body text extracted from PDF attachments
    (see `attachments.tsv` GIN index + the worker pipeline). It's an
    EXISTS join rather than a column on items, so it short-circuits
    out of the OR'd metadata clauses.
    """

    title_ = "title"
    # An engineering standard's designation (`NS-EN 1993-1-9`), which
    # publishers often leave out of the title — so a search for the code a
    # standard is known by found nothing unless the file name carried it.
    designation = "designation"
    creators = "creators"
    abstract = "abstract"
    extra = "extra"
    fulltext = "fulltext"


# Any other metadata field can be searched too, as `scope=field:<name>`
# (`field:edition`, `field:DOI`). Opt-in only: the default search stays the
# built-ins above. Each field is one more ilike on the item's JSONB, in the
# scan the other metadata scopes already make, so it needs no index of its
# own — but a query naming dozens of them would still be dozens of
# comparisons per row, hence the cap.
FIELD_SCOPE = re.compile(r"^field:(?P<name>[A-Za-z][A-Za-z0-9_]{0,63})$")
MAX_FIELD_SCOPES = 20

# Fields that already have a scope of their own. `field:designation` is
# the same search as `designation`, so it's folded into it rather than
# ranked as a second, lesser hit on the same text.
_BUILTIN_FOR_FIELD = {
    "title": SearchScope.title_,
    "designation": SearchScope.designation,
    "creators": SearchScope.creators,
    "abstractNote": SearchScope.abstract,
    "extra": SearchScope.extra,
}

# Declared once so the three search endpoints document it identically.
ScopeQuery = Annotated[
    list[str] | None,
    Query(
        description=(
            "Narrow `q` to these fields; repeatable. One of "
            + ", ".join(s.value for s in SearchScope)
            + ", or `field:<name>` for any other metadata field "
            f"(at most {MAX_FIELD_SCOPES}). Default: the named scopes."
        ),
    ),
]


def parse_scopes(raw: list[str] | None) -> tuple[set[SearchScope], list[str]] | None:
    """`scope=` values as (built-in scopes, extra metadata field names).

    None when no scope was given — the default search. An unknown value
    is a 422 naming it, rather than silently searching less than asked.
    """
    if raw is None:
        return None
    builtins: set[SearchScope] = set()
    fields: list[str] = []
    for value in raw:
        if value in SearchScope._value2member_map_:
            builtins.add(SearchScope(value))
            continue
        m = FIELD_SCOPE.match(value)
        if m is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"Unknown search scope {value!r}: use one of "
                f"{', '.join(s.value for s in SearchScope)}, or field:<name>",
            )
        name = m["name"]
        if name in _BUILTIN_FOR_FIELD:
            builtins.add(_BUILTIN_FOR_FIELD[name])
        elif name not in fields:
            fields.append(name)
    if len(fields) > MAX_FIELD_SCOPES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"At most {MAX_FIELD_SCOPES} metadata fields per search",
        )
    return builtins, fields


@dataclass(frozen=True)
class _Search:
    """A parsed `?q=` + `?scope=` pair, ready to bolt onto a select().

    `where` ORs together the enabled field matches; `rank` sorts title
    hits above creator hits above body-text hits, so a query like "002"
    that matches hundreds of PDF bodies doesn't bury the handful of
    title hits past the first page. `matches_nothing` is the one case
    that isn't a filter: every scope switched off, which by definition
    matches nothing and is cheaper to answer than to ask.

    Shared by the per-space listing and the cross-space search below, so
    the two can't drift into disagreeing about what a query means.
    """

    where: ColumnElement[bool] | None = None
    rank: ColumnElement[int] | None = None
    matches_nothing: bool = False


def _parse_search(q: str | None, scope: list[str] | None) -> _Search:
    """Build the search predicate for `q`, narrowed to `scope`.

    Metadata is matched **word by word**: every whitespace-separated
    word of `q` has to occur, case-insensitively, somewhere in the
    selected fields — not necessarily in the same field, nor next to the
    others. That is what someone typing two words expects, and it is what
    lets `EN 1993` find a title written `EN1993` or `EN-1993`. A single
    substring of the whole query found neither. Each word is a literal
    substring: `%` and `_` in it are escaped rather than wildcards.

    Creators are a JSONB array of objects, so we cast to text and ilike
    the result — that matches first/last/`name` without a normalised
    people table.

    The `fulltext` scope bolts on an EXISTS against the per-page text the
    extraction worker fills, so a PDF body match surfaces the parent item
    alongside metadata hits. It stays a match of the whole phrase: that is
    what the reader's find tool and the per-page hit snippets look for, and
    the listing has to agree with them about which pages match.
    """
    # Parsed before the empty-query shortcut, so a bad scope is refused
    # whether or not there is anything to search for yet.
    parsed = parse_scopes(scope)
    if not q or not q.strip():
        return _Search()

    enabled, extra_fields = parsed if parsed is not None else (set(SearchScope), [])
    cleaned = q.strip()
    words = [f"%{_escape_ilike(w)}%" for w in cleaned.split()]

    fields: dict[SearchScope, ColumnElement[str]] = {
        SearchScope.title_: Item.data["title"].astext,
        SearchScope.designation: Item.data["designation"].astext,
        SearchScope.creators: cast(Item.data["creators"], String),
        SearchScope.abstract: Item.data["abstractNote"].astext,
        SearchScope.extra: Item.data["extra"].astext,
    }
    # `->>` gives a number or a list as its JSON text, which is what a
    # substring match on "74" or a keyword wants anyway.
    field_columns = [Item.data[name].astext for name in extra_fields]

    def every_word_in(field: ColumnElement[str]) -> ColumnElement[bool]:
        return and_(*(field.ilike(w, escape="\\") for w in words))

    title_clause = every_word_in(fields[SearchScope.title_])
    designation_clause = every_word_in(fields[SearchScope.designation])
    creators_clause = every_word_in(fields[SearchScope.creators])
    abstract_clause = every_word_in(fields[SearchScope.abstract])
    extra_clause = every_word_in(fields[SearchScope.extra])

    clauses = []
    searched = [field for s, field in fields.items() if s in enabled] + field_columns
    if searched:
        # Each word somewhere among the searched fields.
        clauses.append(
            and_(
                *(
                    or_(*(field.ilike(w, escape="\\") for field in searched))
                    for w in words
                )
            )
        )
    if SearchScope.fulltext in enabled:
        # Case-insensitive substring match, exactly like the reader's
        # in-PDF Ctrl-F find tool — a search for "Test" picks up
        # "Testing", "Latest", etc. The lexeme-based tsvector approach
        # stems those substrings away, which surprised users (an item
        # shows up under Ctrl-F but not in the library search). The same
        # matcher powers /fulltext-hits so the listing and the expansion
        # always agree.
        text_needle = f"%{_escape_ilike(cleaned)}%"
        clauses.append(
            select(AttachmentPage.attachment_id)
            .join(Attachment, Attachment.id == AttachmentPage.attachment_id)
            .where(
                Attachment.item_id == Item.id,
                AttachmentPage.text.ilike(text_needle, escape="\\"),
            )
            .exists()
        )

    if not clauses:
        return _Search(matches_nothing=True)

    # Lower number = higher priority. Mirrors the order the SPA already
    # uses to bucket results into "Title hits" / "Creator hits" / etc.
    # sections. A field ranks when it holds every word itself; an item
    # whose words are spread across fields sorts with the body hits. A
    # designation hit sits just under a title hit: someone typing
    # "EN 1993" is naming a document.
    ranked: list[tuple[ColumnElement[bool], int]] = [
        (title_clause, 0),
        (designation_clause, 1),
        (creators_clause, 2),
        (abstract_clause, 3),
        (extra_clause, 4),
    ]
    if field_columns:
        # Any opted-in metadata field holding every word itself.
        ranked.append((or_(*(every_word_in(f) for f in field_columns)), 5))
    return _Search(where=or_(*clauses), rank=case(*ranked, else_=6))


async def _resolve_space(
    db: AsyncSession,
    user: User,
    slug: str,
    minimum: str = SPACE_ROLE_VIEWER,
) -> Space:
    result = await db.execute(select(Space).where(Space.slug == slug))
    space = result.scalar_one_or_none()
    await require_space_role(db, space, user.id, minimum, label="Space not found")
    assert space is not None  # require_space_role raises when it isn't
    return space


async def _resolve_item(
    db: AsyncSession,
    user: User,
    item_id: uuid.UUID,
    *,
    minimum: str = SPACE_ROLE_VIEWER,
    include_trashed: bool = False,
) -> Item:
    """Look up an item the caller is allowed to see. By default trashed
    items 404 — callers that operate on the trash (restore, permanent
    delete) opt in via include_trashed=True.

    `minimum` is the role the caller needs in the item's space: viewer to
    read, editor to change anything.
    """
    item = await db.get(Item, item_id)
    if item is None or (item.deleted_at is not None and not include_trashed):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")
    space = await db.get(Space, item.space_id)
    await require_space_role(db, space, user.id, minimum, label="Item not found")
    return item


async def lock_item(db: AsyncSession, item: Item) -> None:
    """Read `item` again and keep others from writing it until the commit.

    For a write that depends on what the item holds. FOR NO KEY UPDATE, so
    that rows referring to the item can still be added meanwhile.
    """
    locked = await db.get(
        Item, item.id, populate_existing=True, with_for_update={"key_share": True}
    )
    if locked is None or locked.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Item not found")


@router.get("/api/spaces/{slug}/items", response_model=ListItemsResponse)
async def list_items(
    slug: str,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(max_length=200)] = None,
    tag: Annotated[list[str] | None, Query()] = None,
    status_: Annotated[ItemStatus, Query(alias="status")] = ItemStatus.active,
    sort: Annotated[ItemSort, Query()] = ItemSort.updated,
    direction: Annotated[SortDirection, Query()] = SortDirection.desc,
    collection: Annotated[str | None, Query(max_length=64)] = None,
    collection_scope: Annotated[CollectionScope, Query()] = CollectionScope.direct,
    scope: ScopeQuery = None,
    revisions: Annotated[RevisionFilter, Query()] = RevisionFilter.pinned,
) -> dict[str, Any]:
    space = await _resolve_space(db, user, slug)
    # This space plus everything it inherits. One query for the lot: an
    # inherited standard should sort and paginate alongside the space's
    # own items, not arrive as a second list the client has to merge.
    sources = await item_source_space_ids(db, space.id)
    stmt = select(Item).where(Item.space_id.in_(sources))

    if revisions is RevisionFilter.pinned:
        # Hide the revisions this space passed over. Phrased as "there is
        # a pin for my family naming a different item", so a family with
        # no pin keeps every revision and the pinned item keeps itself.
        # Only pins whose own item can be shown count, or a family could
        # disappear altogether. And only active items are hidden: a pin
        # chooses what the library shows, while someone looking through
        # the trash needs to find whatever is in it.
        pins = effective_pins(space.id, sources).subquery()
        stmt = stmt.where(
            or_(
                Item.deleted_at.is_not(None),
                ~select(StandardRevision.item_id)
                .join(pins, pins.c.family_id == StandardRevision.family_id)
                .where(
                    StandardRevision.item_id == Item.id,
                    pins.c.item_id != Item.id,
                )
                .exists(),
            )
        )
    if status_ is ItemStatus.active:
        stmt = stmt.where(Item.deleted_at.is_(None))
    elif status_ is ItemStatus.trashed:
        stmt = stmt.where(Item.deleted_at.is_not(None))
    # `all` skips the deleted_at predicate entirely.

    search = _parse_search(q, scope)
    if search.matches_nothing:
        # Every scope switched off — no matches by definition.
        return {"items": [], "total": 0}
    if search.where is not None:
        stmt = stmt.where(search.where)
    scope_rank = search.rank

    if tag:
        # AND across multiple ?tag= params: each tag must be present.
        # Tags are matched by name (case-insensitive via the CITEXT
        # column) against the normalised `tags` table joined through
        # `item_tags`. Subquery-per-tag keeps the SQL straightforward
        # and the cardinality is small for any single user's library.
        for t in tag:
            t_clean = t.strip()
            if t_clean:
                stmt = stmt.where(
                    select(ItemTag.item_id)
                    .join(Tag, Tag.id == ItemTag.tag_id)
                    .where(
                        ItemTag.item_id == Item.id,
                        # Every source space, not just this one: an
                        # inherited standard carries the tags it was
                        # given where it lives, and filtering against
                        # only the local tag table would drop it.
                        Tag.space_id.in_(sources),
                        Tag.name == t_clean,
                    )
                    .exists()
                )

    if collection:
        # Special-cased "unfiled" → items with no collection memberships.
        if collection == "unfiled":
            stmt = stmt.where(
                ~select(ItemCollection.item_id)
                .where(ItemCollection.item_id == Item.id)
                .exists()
            )
        else:
            try:
                cid = uuid.UUID(collection)
            except ValueError as e:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "collection must be a UUID or 'unfiled'",
                ) from e
            # The folder has to be one this space can actually see:
            # its own, or one that came across with an inherited item
            # (`sources` is exactly that set). Without this check a
            # collection id from an unrelated space is a valid filter
            # that matches nothing, so the listing comes back 200 and
            # empty -- which reads as "this space is empty" rather than
            # "that filter does not belong here", and is invisible in
            # the logs.
            owner_space_id = (
                await db.execute(
                    select(Collection.space_id).where(Collection.id == cid)
                )
            ).scalar_one_or_none()
            if owner_space_id is None or owner_space_id not in sources:
                raise HTTPException(
                    status.HTTP_404_NOT_FOUND,
                    "No such collection in this space",
                )
            filed_here = (
                select(ItemCollection.item_id)
                .where(
                    ItemCollection.item_id == Item.id,
                    ItemCollection.collection_id == cid,
                )
                .exists()
            )
            if collection_scope is CollectionScope.subcollections:
                # EXISTS rather than a join: an item filed in two
                # different subcollections would otherwise come back
                # twice. Excluding the parent's own members keeps this
                # listing disjoint from the `direct` one, so the two
                # can be shown one above the other without repeats.
                stmt = stmt.where(
                    select(ItemCollection.item_id)
                    .where(
                        ItemCollection.item_id == Item.id,
                        ItemCollection.collection_id.in_(
                            _descendant_collection_ids(cid)
                        ),
                    )
                    .exists(),
                    ~filed_here,
                )
            else:
                stmt = stmt.where(filed_here)

    # Sort. Title sort dips into the JSONB blob via data->>'title' and
    # is therefore not index-backed; build an expression index when the
    # row count makes it noticeable.
    sort_columns = {
        ItemSort.updated: Item.updated_at,
        ItemSort.created: Item.created_at,
        ItemSort.title_: Item.data["title"].astext,
        ItemSort.type_: Item.item_type,
    }
    primary = sort_columns[sort]
    primary = primary.asc() if direction is SortDirection.asc else primary.desc()
    # Stable order tie-breaker on id keeps pagination consistent across
    # rows that share the primary sort key. ``scope_rank`` (only set
    # during a search) leads so title hits surface above body-text
    # hits regardless of update time.
    if scope_rank is not None:
        stmt = stmt.order_by(scope_rank, primary, Item.id)
    else:
        stmt = stmt.order_by(primary, Item.id)

    # Total across all matches for this filter set — drives the
    # "X items" header in the SPA without it having to fetch every
    # page. ``order_by(None)`` strips the ORDER BY since count() over
    # a sub-select doesn't need ordering and Postgres rejects an
    # ORDER BY in some sub-select contexts otherwise.
    count_stmt = select(func.count()).select_from(
        stmt.order_by(None).subquery()
    )
    total = (await db.execute(count_stmt)).scalar_one()

    result = await db.execute(stmt.limit(limit).offset(offset))
    items = await _attach_collection_ids(
        db, list(result.scalars().all()), home_space_id=space.id
    )
    return {"items": items, "total": total}


@router.get("/api/me/items", response_model=ListItemsResponse)
async def search_my_items(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(max_length=200)] = None,
    space: Annotated[list[str] | None, Query()] = None,
    status_: Annotated[ItemStatus, Query(alias="status")] = ItemStatus.active,
    sort: Annotated[ItemSort, Query()] = ItemSort.updated,
    direction: Annotated[SortDirection, Query()] = SortDirection.desc,
    scope: ScopeQuery = None,
) -> dict[str, Any]:
    """Search every space the caller can read, in one query.

    The per-space listing answers "what is in this library"; this answers
    "where is that document", which is the landing page's question and
    has no one space to ask it of. The scope is the same set
    `/api/me/spaces?include_inherited=true` reports: spaces owned, spaces
    shared with the caller, and the spaces those subscribe to.

    **One row per item, however many ways the caller can reach it.** A
    standard in a shared Standards space that their personal shelf also
    subscribes to is reachable twice, and searching each space separately
    would report it twice. Items live in exactly one space, so a single
    query bounded by the readable set can't double-count — which is the
    main reason this is one endpoint rather than a fan-out in the client.

    `space=<slug>` narrows to the named spaces and is repeatable, so the
    UI can offer the set as checkboxes and filter one out. It selects on
    where an item *lives*, not on which of the caller's spaces can reach
    it: the inherited spaces are listed separately in the same set, so
    unchecking one removes exactly its items and nothing else. A slug the
    caller can't read is a 404 rather than a silent drop: a filter that
    quietly matches nothing reads as "no results" and hides the mistake.

    Two deliberate omissions against the per-space listing. Pinned
    standard revisions are a property of a space's library — which
    edition *this project* builds to — so a search that spans spaces has
    no pin to apply and shows every revision. And `is_inherited` is
    always false here: it means "reached from the space you asked about",
    and this route asks about all of them. `space_id` still says where
    each item lives.
    """
    sources: Select[tuple[uuid.UUID]] | list[uuid.UUID] = readable_item_space_ids(
        user.id
    )
    if space is not None:
        wanted = [s.strip() for s in space if s.strip()]
        if not wanted:
            # Every space filtered out — the space-filter twin of "every
            # scope switched off", and the same answer.
            return {"items": [], "total": 0}
        rows = (
            await db.execute(
                select(Space.id, Space.slug).where(
                    Space.slug.in_(wanted),
                    Space.id.in_(readable_item_space_ids(user.id)),
                )
            )
        ).all()
        found = {slug for _id, slug in rows}
        missing = [s for s in wanted if s not in found]
        if missing:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"No such space: {', '.join(sorted(missing))}",
            )
        sources = [space_id for space_id, _slug in rows]

    stmt = select(Item).where(Item.space_id.in_(sources))

    if status_ is ItemStatus.active:
        stmt = stmt.where(Item.deleted_at.is_(None))
    elif status_ is ItemStatus.trashed:
        stmt = stmt.where(Item.deleted_at.is_not(None))

    search = _parse_search(q, scope)
    if search.matches_nothing:
        return {"items": [], "total": 0}
    if search.where is not None:
        stmt = stmt.where(search.where)

    sort_columns = {
        ItemSort.updated: Item.updated_at,
        ItemSort.created: Item.created_at,
        ItemSort.title_: Item.data["title"].astext,
        ItemSort.type_: Item.item_type,
    }
    primary = sort_columns[sort]
    primary = primary.asc() if direction is SortDirection.asc else primary.desc()
    if search.rank is not None:
        stmt = stmt.order_by(search.rank, primary, Item.id)
    else:
        stmt = stmt.order_by(primary, Item.id)

    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = (await db.execute(count_stmt)).scalar_one()

    result = await db.execute(stmt.limit(limit).offset(offset))
    items = await _attach_collection_ids(db, list(result.scalars().all()))
    return {"items": items, "total": total}


@router.post(
    "/api/spaces/{slug}/items",
    response_model=ItemResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_item(
    slug: str,
    payload: ItemCreate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    space = await _resolve_space(db, user, slug, SPACE_ROLE_EDITOR)
    item = Item(
        space_id=space.id,
        item_type=payload.item_type,
        data=payload.data,
        created_by=user.id,
    )
    db.add(item)
    await db.flush()
    record(
        db,
        user,
        AuditAction.item_create,
        space_id=space.id,
        target_type="item",
        target_id=item.id,
        label=item_label(item),
        details={"item_type": item.item_type},
    )
    await db.commit()
    await db.refresh(item)
    return (await _attach_collection_ids(db, [item]))[0]


@router.get("/api/items/{item_id}", response_model=ItemResponse)
async def get_item(
    item_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    item = await _resolve_item(db, user, item_id)
    return (await _attach_collection_ids(db, [item]))[0]


class FulltextHit(BaseModel):
    page_number: int
    snippet_html: str


class FulltextHitsAttachment(BaseModel):
    attachment_id: uuid.UUID
    filename: str
    hits: list[FulltextHit]


@router.get(
    "/api/items/{item_id}/fulltext-hits",
    response_model=list[FulltextHitsAttachment],
)
async def fulltext_hits(
    item_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
) -> list[dict[str, Any]]:
    """Per-page snippet hits for the search expansion in LibraryPage.

    Substring/ILIKE-based — same matcher as the reader's in-PDF find
    tool, so the listing-level "this item matches" and the expansion
    "here are the pages" always agree. Snippet HTML is built in
    Python with html.escape + a single `<mark>` wrap so the client
    can render via dangerouslySetInnerHTML safely.
    """
    item = await _resolve_item(db, user, item_id)
    cleaned = q.strip()
    if not cleaned:
        return []

    att_rows = (
        await db.execute(
            select(Attachment.id, Attachment.filename).where(
                Attachment.item_id == item.id
            )
        )
    ).all()
    if not att_rows:
        return []

    text_needle = f"%{_escape_ilike(cleaned)}%"

    out: list[dict[str, Any]] = []
    for att_id, filename in att_rows:
        page_rows = (
            await db.execute(
                select(
                    AttachmentPage.page_number,
                    AttachmentPage.text,
                )
                .where(
                    AttachmentPage.attachment_id == att_id,
                    AttachmentPage.text.ilike(text_needle, escape="\\"),
                )
                .order_by(AttachmentPage.page_number.asc())
            )
        ).all()
        if not page_rows:
            continue
        hits: list[dict[str, Any]] = []
        for page_number, text in page_rows:
            snippet = _build_snippet(text, cleaned)
            if snippet is None:
                continue
            hits.append({"page_number": page_number, "snippet_html": snippet})
        if hits:
            out.append(
                {
                    "attachment_id": att_id,
                    "filename": filename,
                    "hits": hits,
                }
            )
    return out


@router.patch(
    "/api/items/{item_id}",
    response_model=ItemResponse,
    responses={409: {"model": ItemConflict}},
)
async def update_item(
    item_id: uuid.UUID,
    payload: ItemUpdate,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any] | JSONResponse:
    item = await _resolve_item(db, user, item_id, minimum=SPACE_ROLE_EDITOR)
    # Another save may have been committed since that read, or be about to.
    await lock_item(db, item)
    changed: list[str] = []
    if payload.base is not None:
        base = payload.base
        # The type is merged like a field of its own.
        merged_type, fields = merge_edit(
            {"item_type": base.item_type},
            {"item_type": payload.item_type or base.item_type},
            {"item_type": item.item_type},
        )
        merged_data, data_fields = merge_edit(
            base.data,
            base.data if payload.data is None else payload.data,
            item.data,
        )
        fields += data_fields
        if fields:
            return JSONResponse(
                ItemConflict(
                    detail="Somebody else changed this meanwhile: " + ", ".join(fields),
                    fields=fields,
                    current=ItemBase(item_type=item.item_type, data=item.data),
                ).model_dump(),
                status.HTTP_409_CONFLICT,
            )
        payload = ItemUpdate(item_type=merged_type["item_type"], data=merged_data)
    if payload.item_type is not None and payload.item_type != item.item_type:
        changed.append("item_type")
    if payload.data is not None:
        old = item.data if isinstance(item.data, dict) else {}
        new = payload.data
        changed.extend(
            sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
        )
    if payload.item_type is not None:
        item.item_type = payload.item_type
    if payload.data is not None:
        item.data = payload.data
    # A save that changed nothing is not worth an entry.
    if changed:
        record(
            db,
            user,
            AuditAction.item_update,
            space_id=item.space_id,
            target_type="item",
            target_id=item.id,
            label=item_label(item),
            details={"fields": changed},
        )
    await db.commit()
    await db.refresh(item)
    return (await _attach_collection_ids(db, [item]))[0]


@router.delete("/api/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(
    item_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    permanent: Annotated[bool, Query()] = False,
) -> None:
    """Soft-delete an active item, or hard-delete a trashed one.

    Default behaviour mirrors a "move to trash" gesture — the row stays
    in the table with deleted_at set so the user can restore it. Pass
    ?permanent=true on a row that is already trashed to drop it for
    good (used by Empty Trash). Trying to permanent-delete an active
    item is rejected so a single accidental click can't take an item
    straight off the shelf.
    """
    item = await _resolve_item(
        db, user, item_id, minimum=SPACE_ROLE_EDITOR, include_trashed=permanent
    )
    if permanent:
        if item.deleted_at is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Item must be trashed before it can be permanently deleted",
            )
        action = AuditAction.item_delete
    else:
        action = AuditAction.item_trash
    # Captured before the row goes: the label has to outlive it.
    record(
        db,
        user,
        action,
        space_id=item.space_id,
        target_type="item",
        target_id=item.id,
        label=item_label(item),
        details={"item_type": item.item_type},
    )
    if permanent:
        # Attachment, derivation and processing rows cascade with the item,
        # but their objects don't: collect the keys now, delete them once
        # the commit has gone through.
        attachment_ids = (
            await db.execute(
                select(Attachment.id).where(Attachment.item_id == item.id)
            )
        ).scalars().all()
        async with storage.delete_attachment_blobs(db, attachment_ids):
            await db.delete(item)
            await db.commit()
    else:
        item.deleted_at = datetime.now(UTC)
        await db.commit()


@router.post("/api/items/{item_id}/restore", response_model=ItemResponse)
async def restore_item(
    item_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, Any]:
    item = await _resolve_item(
        db, user, item_id, minimum=SPACE_ROLE_EDITOR, include_trashed=True
    )
    if item.deleted_at is None:
        # No-op restore is fine to expose; just don't write.
        return (await _attach_collection_ids(db, [item]))[0]
    item.deleted_at = None
    record(
        db,
        user,
        AuditAction.item_restore,
        space_id=item.space_id,
        target_type="item",
        target_id=item.id,
        label=item_label(item),
    )
    await db.commit()
    await db.refresh(item)
    return (await _attach_collection_ids(db, [item]))[0]
