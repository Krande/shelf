"""Which stored objects no database row names. Reads only.

- The bucket is listed page by page, and the rows are read *after* each
  page, so an object whose row was committed before it was listed is always
  found. The other way round, every upload finished between the two steps
  would look unused.
- Worker results, ``/api/v1/upload`` and item copies store an object before
  its row is committed. An age limit covers those. An item copy commits only
  after its last object, however long that takes, so everything stored since
  the oldest transaction still open began is left out as well.
- ``<key>.original`` is in no column. It belongs to the row at ``<key>``,
  whatever ``original_preserved_at`` says: that stays empty when the commit
  failed after the copy was made.
- What this database can't be shown to have stored is kept apart: another
  installation may own it.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session_factory
from ..models import Attachment, AttachmentDerivation, AuditEvent, Item, Space
from . import storage
from .storage import StoredObject

DEFAULT_MIN_AGE = timedelta(hours=24)
# Storing one large object, retries included, and committing its row.
SMALLEST_MIN_AGE = timedelta(hours=1)
# The store's clock and the database's may differ.
CLOCK_MARGIN = timedelta(minutes=5)

BLIND_SPOTS = (
    "Unfinished multipart uploads, and old versions in a bucket that keeps them, are not seen.",
    "If this database is a clone, or was restored from an older dump, files stored since then "
    "look unused although they aren't.",
)


class NoReportError(Exception):
    """There is no report, because it would be incomplete or misleading.
    The message is one line, for the person who asked."""


# ── Key layout ───────────────────────────────────────────────────────────────

# Keys from before a key began with its space. Nothing writes these any more.
_OLD_LAYOUT = "items/{item}/attachments/{attachment}"
_NO_ID = uuid.UUID(int=0)
# The directories Shelf stores in. Only these are listed: the rest isn't
# Shelf's, and a key obstore can't represent ends a whole listing.
DIRECTORIES = tuple(
    key.split("/")[0]
    for key in (_OLD_LAYOUT, storage.attachment_storage_key(_NO_ID, _NO_ID, _NO_ID))
)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class KeyParts:
    """What a key Shelf gives says about its object."""

    upload: str
    space: uuid.UUID | None
    item: uuid.UUID
    attachment: uuid.UUID
    kind: str


def parse_key(key: str) -> KeyParts | None:
    """None for a key Shelf doesn't give."""
    ids = [uuid.UUID(m) for m in _UUID.findall(key)[:3]]
    if key.startswith(_OLD_LAYOUT.split("{")[0]) and len(ids) >= 2:
        space, (item, attachment) = None, ids[:2]
        upload = _OLD_LAYOUT.format(item=item, attachment=attachment)
    elif len(ids) == 3:
        space, item, attachment = ids
        upload = storage.attachment_storage_key(space, item, attachment)
    else:
        return None
    rendering = key.removeprefix(storage.derived_prefix(upload))
    if key == upload:
        kind = "upload"
    elif key == storage.original_key(upload):
        kind = "second copy"
    elif rendering != key and rendering:
        kind = "rendering"
    else:
        return None
    return KeyParts(upload, space, item, attachment, kind)


# ── The report ───────────────────────────────────────────────────────────────


@dataclass
class Group:
    objects: int = 0
    bytes: int = 0
    oldest: datetime | None = None
    newest: datetime | None = None
    # Of objects no row names.
    keys: list[str] = field(default_factory=list)

    def add(self, o: StoredObject) -> None:
        self.objects += 1
        self.bytes += o.size
        self.oldest = min(self.oldest or o.modified, o.modified)
        self.newest = max(self.newest or o.modified, o.modified)


Groups = dict[str, Group]


@dataclass
class Report:
    # Only objects stored before this are judged.
    judged_before: datetime
    # Set when an open transaction moved that back.
    open_transaction_since: datetime | None = None
    listed: Group = field(default_factory=Group)
    in_use: Group = field(default_factory=Group)
    too_recent: Group = field(default_factory=Group)
    unused: Groups = field(default_factory=dict)
    # The attachment has a row, which names another key.
    misplaced: Groups = field(default_factory=dict)
    maybe_foreign: Groups = field(default_factory=dict)
    second_copies: Groups = field(default_factory=dict)
    not_listed: list[str] = field(default_factory=list)
    downloaded_bytes: int = 0
    blind_spots: tuple[str, ...] = BLIND_SPOTS


def _add(groups: Groups, name: str, o: StoredObject, *, key: bool = False) -> None:
    group = groups.setdefault(name, Group())
    group.add(o)
    if key:
        group.keys.append(o.key)


# ── Database ─────────────────────────────────────────────────────────────────


def _one_line(e: BaseException) -> str:
    # A DBAPIError's own text carries the statement and its values.
    cause = e.orig if isinstance(e, DBAPIError) and e.orig is not None else e
    lines = str(cause).strip().splitlines()
    return lines[0][:300] if lines else type(cause).__name__


@asynccontextmanager
async def read_only_session() -> AsyncIterator[AsyncSession]:
    """A session in a transaction of its own that can't write. Each sees
    what is committed by the time it asks."""
    try:
        async with session_factory() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            yield db
    # Failing to connect raises asyncpg's own errors or an OSError.
    except (SQLAlchemyError, asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
        raise NoReportError(f"the database can't be read: {_one_line(e)}") from e


async def _oldest_open_transaction(db: AsyncSession) -> datetime | None:
    # Postgres's own processes, such as autovacuum, have no role; they store
    # nothing, and are hidden from every ordinary role.
    began, hidden = (
        await db.execute(
            text(
                "SELECT min(xact_start), "
                "count(*) FILTER (WHERE query = '<insufficient privilege>') "
                "FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND usesysid IS NOT NULL"
            )
        )
    ).one()
    if hidden:
        raise NoReportError(
            "this database role can't see the transactions of other roles, so files "
            "being stored right now would look unused; connect as the API does"
        )
    return began if isinstance(began, datetime) else None


async def _named(db: AsyncSession, keys: Collection[str]) -> tuple[set[str], set[str]]:
    """Which of ``keys`` a row names, and which are the ``.original`` of an
    upload that has a row. Only uploads have one, renderings don't."""
    suffix = storage.ORIGINAL_SUFFIX
    asked = {*keys, *(k.removesuffix(suffix) for k in keys)}
    upload, rendering = Attachment.storage_key, AttachmentDerivation.storage_key
    uploads = set((await db.execute(select(upload).where(upload.in_(asked)))).scalars())
    renderings = (await db.execute(select(rendering).where(rendering.in_(keys)))).scalars()
    named = uploads.union(renderings).intersection(keys)
    copies = {k for k in keys if k not in named and k.removesuffix(suffix) in uploads}
    return named, copies


@dataclass
class _Known:
    """What the database knows of the objects no storage key names."""

    parents: set[str]
    # Attachment → the key its row names.
    attachments: dict[uuid.UUID, str]
    # Spaces and items, and attachments and items in the audit log.
    ids: set[uuid.UUID]


async def _known(db: AsyncSession, keys: Collection[str], parts: Collection[KeyParts]) -> _Known:
    # Shelf writes only keys here that a storage_key names too, but the
    # worker API takes any.
    parent = AttachmentDerivation.parent_storage_key
    parents = set((await db.execute(select(parent).where(parent.in_(keys)))).scalars())
    rows = await db.execute(
        select(Attachment.id, Attachment.storage_key).where(
            Attachment.id.in_({p.attachment for p in parts})
        )
    )
    attachments = {id_: key for id_, key in rows}
    ids: set[uuid.UUID] = set()
    items = {p.item for p in parts}
    for query in (
        select(Space.id).where(Space.id.in_({p.space for p in parts if p.space})),
        select(Item.id).where(Item.id.in_(items)),
        # Deleting is on record: the object was this database's.
        select(AuditEvent.target_id).where(
            AuditEvent.target_type.in_(("item", "attachment")),
            AuditEvent.target_id.in_(items | {p.attachment for p in parts}),
        ),
    ):
        ids.update(id_ for id_ in (await db.execute(query)).scalars() if id_)
    return _Known(parents, attachments, ids)


# ── Judging ──────────────────────────────────────────────────────────────────


def _judge(o: StoredObject, parts: KeyParts | None, known: _Known, report: Report) -> None:
    """Sort an object that no storage key names."""
    if o.key in known.parents:
        report.in_use.add(o)
        return
    if parts is None:
        _add(report.maybe_foreign, "not a name Shelf gives", o, key=True)
        return
    row_key = known.attachments.get(parts.attachment)
    if row_key is not None and row_key != parts.upload:
        _add(report.misplaced, parts.kind, o, key=True)
    elif row_key is not None:
        _add(report.unused, f"{parts.kind}, attachment exists", o, key=True)
    elif {parts.space, parts.item, parts.attachment} & known.ids:
        _add(report.unused, f"{parts.kind}, attachment gone", o, key=True)
    elif parts.space:
        _add(report.maybe_foreign, "in a space this database doesn't have", o, key=True)
    else:
        # The old layout names no space, so nothing tells whose it is.
        _add(report.maybe_foreign, "old layout, attachment unknown", o, key=True)


IDENTICAL_ETAG = "identical to the upload (same ETag)"
IDENTICAL_SHA256 = "identical to the upload (same SHA-256)"
NOT_PROVED = "same size as the upload, not proved identical"
DIFFERENT = "different from the upload: the only original"
UPLOAD_MISSING = "the upload is missing: the only copy"
RECENT_COPY = "too recent to compare"

_MD5_ETAG = re.compile(r'"?[0-9a-f]{32}(?:-\d+)?"?')


def compare_copy(copy: StoredObject, upload: StoredObject) -> str:
    """What size and ETag prove about a second copy.

    An ETag made from MD5 sums, of the whole object or of its parts, is the
    same only for the same bytes. Different ones prove nothing: the same
    bytes may have been stored in other parts.
    """
    if copy.size != upload.size:
        return DIFFERENT
    if copy.etag and copy.etag == upload.etag and _MD5_ETAG.fullmatch(copy.etag):
        return IDENTICAL_ETAG
    return NOT_PROVED


async def _verify_copy(copy_key: str, upload_key: str, report: Report) -> str:
    async with storage.object_client() as client:
        read = [await storage.object_sha256(key, client) for key in (copy_key, upload_key)]
    report.downloaded_bytes += sum(r[1] for r in read if r)
    # One that is gone by now was deleted since it was listed.
    if read[0] is None or read[1] is None:
        return NOT_PROVED
    return IDENTICAL_SHA256 if read[0][0] == read[1][0] else DIFFERENT


async def _judge_page(
    page: Sequence[StoredObject], before: StoredObject | None, report: Report, *, verify: bool
) -> None:
    """``before`` is the object listed just before this page."""
    async with read_only_session() as db:
        named, copies = await _named(db, [o.key for o in page])
        in_use = named | copies
        unnamed = [o for o in page if o.key not in in_use and o.modified < report.judged_before]
        parts = {o.key: parse_key(o.key) for o in unnamed}
        if unnamed:
            known = await _known(db, parts.keys(), [p for p in parts.values() if p])
    for o in unnamed:
        _judge(o, parts[o.key], known, report)

    for o in page:
        report.listed.add(o)
        previous, before = before, o
        if o.key not in in_use:
            if o.modified >= report.judged_before:
                report.too_recent.add(o)
            continue
        report.in_use.add(o)
        if o.key not in copies:
            continue
        upload_key = o.key.removesuffix(storage.ORIGINAL_SUFFIX)
        # S3 lists in the order of the keys, so the upload came just before.
        upload = previous
        if upload is None or upload.key != upload_key:
            upload = await storage.stored_object(upload_key)
        if upload is None:
            verdict = UPLOAD_MISSING
        elif max(o.modified, upload.modified) >= report.judged_before:
            verdict = RECENT_COPY
        else:
            verdict = compare_copy(o, upload)
            if verify and verdict == NOT_PROVED:
                verdict = await _verify_copy(o.key, upload_key, report)
        _add(report.second_copies, verdict, o)


async def build_report(
    *, min_age: timedelta = DEFAULT_MIN_AGE, verify: bool = False, now: datetime | None = None
) -> Report:
    """Raises ``NoReportError`` rather than returning part of a report."""
    if min_age < SMALLEST_MIN_AGE:
        raise NoReportError("the age limit must be at least 1 hour")
    async with read_only_session() as db:
        if (await db.execute(select(Attachment.id).limit(1))).first() is None:
            raise NoReportError(
                "the database has no attachment, so every file would look unused; "
                "is it the one that belongs to this bucket?"
            )
        open_since = await _oldest_open_transaction(db)
    try:
        report = Report(judged_before=(now or datetime.now(UTC)) - min_age)
    except OverflowError:
        raise NoReportError("the age limit is too long") from None
    if open_since is not None and open_since - CLOCK_MARGIN < report.judged_before:
        report.judged_before = open_since - CLOCK_MARGIN
        report.open_transaction_since = open_since
    try:
        top = await storage.list_top_level()
        report.not_listed = [n for n in top if n not in {f"{d}/" for d in DIRECTORIES}]
        before: StoredObject | None = None
        for directory in DIRECTORIES:
            async for page in storage.list_objects(directory):
                await _judge_page(page, before, report, verify=verify)
                before = page[-1] if page else before
    except storage.StorageUnavailableError as e:
        raise NoReportError(f"the store can't be read: {_one_line(e)}") from e
    return report


# ── Output ───────────────────────────────────────────────────────────────────


def _size(n: int) -> str:
    value, unit = float(n), "B"
    for larger in ("KiB", "MiB", "GiB", "TiB"):
        if value < 1024:
            break
        value, unit = value / 1024, larger
    return f"{value:.0f} B" if unit == "B" else f"{value:.1f} {unit}"


def _utc(at: datetime, form: str = "%Y-%m-%d") -> str:
    return at.astimezone(UTC).strftime(form)


def _line(name: str, g: Group) -> str:
    span = f"  {_utc(g.oldest)} to {_utc(g.newest)}" if g.oldest and g.newest else ""
    return f"  {name:<48}{g.objects:>9}  {_size(g.bytes):>10}{span}"


def as_text(report: Report, *, keys: bool = False) -> str:
    minute = "%Y-%m-%d %H:%M UTC"
    out = [f"Judged: objects stored before {_utc(report.judged_before, minute)}."]
    if report.open_transaction_since:
        since = _utc(report.open_transaction_since, minute)
        out.append(f"A database transaction is open since {since}.")
    out += [
        "",
        _line("listed", report.listed),
        _line("in use", report.in_use),
        _line("no row yet, too recent to judge", report.too_recent),
    ]
    sections: list[tuple[str, Mapping[str, Group]]] = [
        ("No row names these:", report.unused),
        (
            "The attachment's row names another key. Each of these may be the only copy of a file:",
            report.misplaced,
        ),
        ("No row names these, but they may not be Shelf's:", report.maybe_foreign),
        ("Second copies of uploads, counted as in use:", report.second_copies),
    ]
    for title, groups in sections:
        out += ["", title, *(_line(name, groups[name]) for name in sorted(groups))]
        if not groups:
            out.append("  none")
    if keys:
        for title, groups in sections[:3]:
            found = [f"  {k}" for name in sorted(groups) for k in groups[name].keys]
            if found:
                out += ["", f"Keys. {title}", *found]
    if report.downloaded_bytes:
        out += ["", f"Downloaded to compare: {_size(report.downloaded_bytes)}"]
    if report.not_listed:
        more = ", ..." if len(report.not_listed) > 10 else ""
        out += ["", "In the bucket, not looked at: " + ", ".join(report.not_listed[:10]) + more]
    return "\n".join([*out, "", "Not covered:", *(f"  {b}" for b in report.blind_spots)])


def as_json(report: Report, *, keys: bool = False) -> str:
    def plain(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        raise TypeError(type(value).__name__)

    data: dict[str, Any] = asdict(report)
    for value in data.values():
        for group in value.values() if isinstance(value, dict) else ():
            if not keys and isinstance(group, dict):
                del group["keys"]
        if isinstance(value, dict) and "objects" in value:
            # Only objects no row names have their keys kept.
            value.pop("keys", None)
    return json.dumps(data, default=plain, indent=2)
