"""Failures → issues on the instance's tracker. Off unless an admin turns it on.

The pieces, in the order a failure meets them:

1. **Capture** (`capture`). Called from the request middleware for an
   unhandled exception and from the worker when it gives up on a job.
   It only schedules a task and returns: the request or job that failed
   is never held up or broken by reporting. The task checks the switch
   (cached for a few seconds), scrubs and fingerprints the failure
   (`failure_report.py`) and upserts one `failure_fingerprints` row —
   which is the queue. Nothing is recorded while the switch is off, so
   turning it on does not unload a backlog onto the tracker.

2. **Post** (`post_pending`, run every few seconds by `run_poster` in
   the API process). Rows with unreported occurrences become, per
   fingerprint, a new issue labelled `failure-fp:<hash>`; later, a
   comment with the count (at most once per interval) and a reopen if
   the issue was closed. A Postgres advisory lock keeps it to one
   poster across replicas. Failed posts back off exponentially; new
   issues are capped per hour across all fingerprints. Every attempt,
   good or bad, lands in `issue_report_posts` for the admin panel.

The token is read from settings at post time and handed to the client;
it is never stored, logged, or returned by any endpoint.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import and_, delete, func, or_, select, text, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import __version__
from ..config import settings
from ..models import (
    SETTINGS_ROW_ID,
    Attachment,
    AttachmentPage,
    FailureFingerprint,
    IssueReportPost,
    IssueReportSettings,
    Item,
)
from .failure_report import (
    CORPUS_CAP,
    FailureReport,
    build_report,
    comment_body,
    issue_body,
    issue_label,
    issue_title,
    rescrub,
)
from .forge_client import (
    Check,
    Forge,
    ForgeClient,
    ForgeConfigError,
    ForgeError,
    validate_base_url,
    validate_repository,
)

log = logging.getLogger(__name__)

# pg_advisory_lock key: any constant unique to this use. "shelfiss".
_LOCK_KEY = 0x7368656C66697373
CONFIG_CACHE_SECONDS = 15.0
POST_BATCH = 20
MAX_BACKOFF_SECONDS = 3600
POST_LOG_RETENTION = timedelta(days=30)

# Tests swap in an httpx.MockTransport here so the API's own routes (the
# test button) talk to a fake forge. Always None in a running instance.
transport_override: httpx.AsyncBaseTransport | None = None


def version_label() -> str:
    tag = settings.image_tag
    return __version__ if not tag or tag == "dev" else f"{__version__} ({tag})"


def _now() -> datetime:
    return datetime.now(UTC)


# ── Configuration ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ReportingConfig:
    enabled: bool = False
    forge: str = "github"
    base_url: str = ""
    repository: str = ""


async def load_config(db: AsyncSession) -> ReportingConfig:
    row = await db.get(IssueReportSettings, SETTINGS_ROW_ID)
    if row is None:
        return ReportingConfig()
    return ReportingConfig(
        enabled=row.enabled,
        forge=row.forge,
        base_url=row.base_url,
        repository=row.repository,
    )


_cache: tuple[float, ReportingConfig] | None = None


def invalidate_cache() -> None:
    global _cache
    _cache = None


async def _cached_config() -> ReportingConfig:
    global _cache
    loop = asyncio.get_running_loop()
    if _cache is not None and loop.time() - _cache[0] < CONFIG_CACHE_SECONDS:
        return _cache[1]
    from ..db import session_factory

    async with session_factory() as db:
        cfg = await load_config(db)
    _cache = (loop.time(), cfg)
    return cfg


def token() -> str:
    return settings.issue_report_token.get_secret_value().strip()


def configured_secrets() -> list[str]:
    """Literal secret values this instance holds, to strike from reports
    wherever they turn up — a connection string in an error, a token
    echoed in a message."""
    out = [
        token(),
        settings.session_secret_key,
        settings.s3_secret_access_key,
        settings.s3_access_key_id,
        *(p.client_secret for p in settings.oidc_providers),
        # A worker on the HTTP backend holds this rather than DB credentials.
        os.environ.get("SHELF_WORKER_API_TOKEN", ""),
    ]
    for url in (settings.database_url, settings.redis_url, settings.nats_url):
        try:
            password = urlsplit(url).password
        except ValueError:
            password = None
        if password:
            out.append(password)
    return [s for s in out if s]


# ── Capture ──────────────────────────────────────────────────────────────────

_pending: set[asyncio.Task[None]] = set()
# A storm of failures must not become a storm of tasks and DB sessions:
# beyond this many captures in flight, further ones are dropped (and
# counted). The ones that do land carry the fingerprint and its count
# goes on rising once the storm eases, so nothing is lost but numbers.
MAX_IN_FLIGHT = 50
dropped = 0


def spawn(coro: Coroutine[Any, Any, None]) -> None:
    """Run `coro` in the background, holding a reference until it ends.
    Never raises: without a running loop, or with MAX_IN_FLIGHT already
    pending, the report is dropped."""
    global dropped
    if len(_pending) >= MAX_IN_FLIGHT:
        coro.close()
        dropped += 1
        if dropped == 1 or dropped % 100 == 0:
            log.warning(
                "issue reporting: %d captures in flight; %d dropped so far",
                len(_pending),
                dropped,
            )
        return
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except Exception:
        coro.close()
        log.debug("failure capture skipped", exc_info=True)
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain() -> None:
    """Wait for captures in flight (tests, and the worker's shutdown)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


def capture(exc: BaseException, *, kind: str, context: str) -> None:
    """Report a failure in this process (the API's request middleware).
    Returns at once and never raises."""
    if _known_off():
        return
    spawn(_capture(exc, kind, context))


def _known_off() -> bool:
    """The cached config, fresh, says off: skip without spawning anything."""
    if _cache is None:
        return False
    try:
        fresh = asyncio.get_running_loop().time() - _cache[0] < CONFIG_CACHE_SECONDS
    except RuntimeError:
        return False
    return fresh and not _cache[1].enabled


async def _capture(exc: BaseException, kind: str, context: str) -> None:
    try:
        if not (await _cached_config()).enabled:
            return
        report, scrub = build_report(exc, kind=kind, context=context, secrets=configured_secrets())
        scrub.log_redactions(report.fingerprint)
        from ..db import session_factory

        # A session of its own: the request's may be mid-rollback, and
        # this must land whatever happened to it.
        async with session_factory() as db:
            await record_report(db, report)
            await db.commit()
    except Exception as err:
        # Reporting must never become a failure of its own; and logging
        # the full trace here could loop if the DB is what is down.
        log.warning("could not record failure for issue reporting: %s", type(err).__name__)


def _strings(value: Any, out: list[str], limit: int = 100) -> None:
    if len(out) >= limit:
        return
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _strings(v, out, limit)
    elif isinstance(value, list):
        for v in value:
            _strings(v, out, limit)


async def _known_user_content(
    db: AsyncSession, attachment_id: uuid.UUID
) -> tuple[list[str], list[str]]:
    """What a job's report must not contain, from the database.

    The file name and every string in the item's metadata (title,
    authors, ...) are struck literally; the document's text — its pages,
    streamed and capped at CORPUS_CAP characters, else the start of the
    extracted text — is what runs of words are checked against. Patterns
    alone cannot recognise either: they are whatever the user uploaded.
    """
    row = (
        await db.execute(
            select(Attachment.filename, Item.data)
            .join(Item, Item.id == Attachment.item_id)
            .where(Attachment.id == attachment_id)
        )
    ).first()
    if row is None:
        return [], []
    literals = [row[0]] if row[0] else []
    _strings(row[1], literals)

    pages: list[str] = []
    size = 0
    result = await db.stream(
        select(AttachmentPage.text)
        .where(AttachmentPage.attachment_id == attachment_id)
        .order_by(AttachmentPage.page_number)
        .execution_options(yield_per=50)
    )
    async for (page_text,) in result:
        if size >= CORPUS_CAP:
            break
        pages.append((page_text or "")[: CORPUS_CAP - size])
        size += len(pages[-1])
    await result.close()
    if not pages:
        text = await db.scalar(
            select(func.left(Attachment.text_content, CORPUS_CAP)).where(
                Attachment.id == attachment_id
            )
        )
        pages = [text] if text else []
    return literals, pages


async def record_report(
    db: AsyncSession,
    report: FailureReport,
    *,
    terminal: bool = True,
    attachment_id: uuid.UUID | None = None,
) -> bool:
    """Queue one failure for posting. The caller commits.

    The one way into the queue: the API's middleware, a worker on the SQL
    backend and the worker endpoint (workers on the HTTP backend) all
    come through here. The report is scrubbed again with what only the
    database knows — the job's document, its metadata and text — and
    with this process's own secrets, so whatever a worker sent, nothing
    of the document's reaches the tracker.

    `terminal=False` is a failed attempt that will be retried: it is
    counted, but is not by itself something to post.

    Returns False, recording nothing, while reporting is switched off.
    """
    if not (await _cached_config()).enabled:
        return False
    literals: list[str] = []
    corpus: list[str] = []
    if attachment_id is not None:
        literals, corpus = await _known_user_content(db, attachment_id)
    # CPU-bound (shingling up to CORPUS_CAP of text, the regex passes):
    # off the event loop, so a big document can't stall the API.
    report, scrub = await asyncio.to_thread(
        rescrub,
        report,
        secrets=configured_secrets(),
        sensitive=literals,
        corpus=corpus,
    )
    scrub.log_redactions(report.fingerprint)

    now = _now()
    hit = 1 if terminal else 0
    stmt = pg_insert(FailureFingerprint).values(
        fingerprint=report.fingerprint,
        kind=report.kind,
        context=report.context,
        error_type=report.error_type,
        message=report.message,
        stack=report.stack,
        version=version_label(),
        count=hit,
        unreported=hit,
        failed_attempts=1,
        first_seen=now,
        last_seen=now,
        attempts=0,
    )
    changes: dict[str, Any] = {
        "failed_attempts": FailureFingerprint.failed_attempts + 1,
    }
    if terminal:
        changes.update(
            count=FailureFingerprint.count + 1,
            unreported=FailureFingerprint.unreported + 1,
            last_seen=now,
            message=stmt.excluded.message,
            stack=stmt.excluded.stack,
            version=stmt.excluded.version,
        )
    await db.execute(
        stmt.on_conflict_do_update(index_elements=[FailureFingerprint.fingerprint], set_=changes)
    )
    log.info(
        "failure %s recorded for issue reporting (%s %s%s)",
        report.fingerprint,
        report.kind,
        report.context,
        "" if terminal else ", attempt",
    )
    return True


# ── Posting ──────────────────────────────────────────────────────────────────


def make_client(
    cfg: ReportingConfig, transport: httpx.AsyncBaseTransport | None = None
) -> ForgeClient:
    """Validate the configuration and build a client. Raises
    ForgeConfigError, before anything is sent, if it is unusable."""
    if cfg.forge not in ("github", "forgejo"):
        raise ForgeConfigError(f"Unknown forge {cfg.forge!r}")
    forge: Forge = "github" if cfg.forge == "github" else "forgejo"
    repo = validate_repository(cfg.repository)
    base = validate_base_url(forge, cfg.base_url, settings.issue_report_allowed_hosts)
    tok = token()
    if not tok:
        raise ForgeConfigError("No token: set SHELF_ISSUE_REPORT_TOKEN in the server's environment")
    return ForgeClient(
        forge=forge,
        repository=repo,
        token=tok,
        base_url=base,
        transport=transport or transport_override,
    )


def _log_post(
    db: AsyncSession,
    action: str,
    *,
    ok: bool,
    fingerprint: str | None = None,
    issue_url: str | None = None,
    error: str | None = None,
) -> None:
    db.add(
        IssueReportPost(
            action=action,
            ok=ok,
            fingerprint=fingerprint,
            issue_url=issue_url,
            error=error,
        )
    )


@dataclass
class _Budget:
    opened: int
    cap: int

    @property
    def spent(self) -> bool:
        return self.opened >= self.cap


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


async def _post_one(
    db: AsyncSession,
    client: ForgeClient,
    fp: FailureFingerprint,
    now: datetime,
    budget: _Budget,
) -> None:
    label = issue_label(fp.fingerprint)
    sending = fp.unreported
    action = "open"
    try:
        if fp.issue_number is None:
            if budget.spent:
                return  # held back; goes out once the hour allows
            existing = await client.find_issue(label)
            if existing is None:
                issue = await client.create_issue(
                    issue_title(fp.kind, fp.context, fp.error_type),
                    issue_body(
                        fingerprint=fp.fingerprint,
                        kind=fp.kind,
                        context=fp.context,
                        error_type=fp.error_type,
                        message=fp.message,
                        stack=fp.stack,
                        version=fp.version,
                        first_seen=_stamp(fp.first_seen),
                        last_seen=_stamp(fp.last_seen),
                        count=fp.count,
                        failed_attempts=fp.failed_attempts,
                    ),
                    [label],
                )
                budget.opened += 1
                fp.issue_number, fp.issue_url = issue.number, issue.url
                _log_post(db, "open", ok=True, fingerprint=fp.fingerprint, issue_url=issue.url)
                _mark_sent(fp, sending, now)
                return
            # Already on the tracker (another instance, or a database
            # restored from before it was posted): adopt it.
            fp.issue_number, fp.issue_url = existing.number, existing.url

        number = fp.issue_number
        action = "comment"
        current = await client.get_issue(number)
        if current.state != "open":
            action = "reopen"
            await client.reopen(number)
            _log_post(db, "reopen", ok=True, fingerprint=fp.fingerprint, issue_url=fp.issue_url)
            action = "comment"
        await client.comment(
            number,
            comment_body(
                new=sending,
                count=fp.count,
                last_seen=_stamp(fp.last_seen),
                version=fp.version,
                message=fp.message,
                failed_attempts=fp.failed_attempts,
            ),
        )
        _log_post(db, "comment", ok=True, fingerprint=fp.fingerprint, issue_url=fp.issue_url)
        _mark_sent(fp, sending, now)
    except ForgeError as exc:
        if action in ("comment", "reopen") and exc.status in (404, 410):
            # The issue is gone (deleted, or transferred away). Start over
            # with a fresh one next time rather than retrying forever.
            fp.issue_number = None
            fp.issue_url = None
        fp.attempts += 1
        delay = min(60 * 2 ** (fp.attempts - 1), MAX_BACKOFF_SECONDS)
        fp.next_attempt_at = now + timedelta(seconds=delay)
        fp.last_error = str(exc)
        _log_post(db, action, ok=False, fingerprint=fp.fingerprint, error=str(exc))
        log.warning("issue report %s for %s failed: %s", action, fp.fingerprint, exc)


def _mark_sent(fp: FailureFingerprint, sent: int, now: datetime) -> None:
    # Subtract rather than zero: occurrences recorded while this post was
    # in flight stay counted for the next one.
    fp.unreported = FailureFingerprint.unreported - sent
    fp.last_posted_at = now
    fp.attempts = 0
    fp.next_attempt_at = None
    fp.last_error = None


async def post_pending(
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> int:
    """One pass of the poster. Returns how many fingerprints it looked at.

    Safe to call from several replicas at once: only the one holding the
    advisory lock does anything.
    """
    from ..db import engine, session_factory

    now = now or _now()
    async with engine.connect() as lock_conn:
        got = await lock_conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LOCK_KEY})
        if not got:
            return 0
        try:
            async with session_factory() as db:
                return await _post_pending(db, now, transport)
        finally:
            await lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _LOCK_KEY})
            await lock_conn.commit()


async def _post_pending(
    db: AsyncSession, now: datetime, transport: httpx.AsyncBaseTransport | None
) -> int:
    cfg = await load_config(db)
    if not cfg.enabled:
        return 0
    try:
        client = make_client(cfg, transport)
    except ForgeConfigError as exc:
        log.warning("issue reporting is on but cannot post: %s", exc)
        return 0

    opened = (
        await db.execute(
            select(func.count())
            .select_from(IssueReportPost)
            .where(
                IssueReportPost.action == "open",
                IssueReportPost.ok.is_(True),
                IssueReportPost.created_at > now - timedelta(hours=1),
            )
        )
    ).scalar_one()
    budget = _Budget(opened=opened, cap=settings.issue_report_max_new_per_hour)

    interval = timedelta(seconds=settings.issue_report_comment_interval_seconds)
    rows = (
        (
            await db.execute(
                select(FailureFingerprint)
                .where(
                    # With no new issues left this hour, new fingerprints
                    # would only fill the batch and be skipped, starving
                    # the comments and reopens behind them.
                    FailureFingerprint.issue_number.is_not(None) if budget.spent else true(),
                    FailureFingerprint.unreported > 0,
                    or_(
                        FailureFingerprint.next_attempt_at.is_(None),
                        FailureFingerprint.next_attempt_at <= now,
                    ),
                    or_(
                        FailureFingerprint.issue_number.is_(None),
                        FailureFingerprint.last_posted_at.is_(None),
                        FailureFingerprint.last_posted_at <= now - interval,
                    ),
                )
                # Existing issues first, for the same reason.
                .order_by(
                    FailureFingerprint.issue_number.is_(None),
                    FailureFingerprint.first_seen,
                )
                .limit(POST_BATCH)
            )
        )
        .scalars()
        .all()
    )

    await db.execute(
        delete(IssueReportPost).where(IssueReportPost.created_at < now - POST_LOG_RETENTION)
    )
    if not rows:
        await db.commit()
        await client.aclose()
        return 0

    async with client:
        for fp in rows:
            await _post_one(db, client, fp, now, budget)
            # Per row, so a post that landed is recorded even if a later
            # one in the batch takes the process down with it.
            await db.commit()
    return len(rows)


async def run_poster(stop: asyncio.Event) -> None:
    """The API's background loop. Never raises; exits when `stop` is set."""
    while not stop.is_set():
        try:
            await post_pending()
        except Exception as err:
            log.warning("issue report poster pass failed: %s: %s", type(err).__name__, err)
        try:
            await asyncio.wait_for(stop.wait(), timeout=settings.issue_report_poll_seconds)
        except TimeoutError:
            pass


def start_poster() -> tuple[asyncio.Event, asyncio.Task[None]]:
    stop = asyncio.Event()
    task: asyncio.Task[None] = asyncio.get_running_loop().create_task(run_poster(stop))
    return stop, task


# ── Admin ────────────────────────────────────────────────────────────────────


async def save_config(db: AsyncSession, cfg: ReportingConfig) -> ReportingConfig:
    """Validate and store. The caller commits.

    Moving to another tracker forgets which issue each fingerprint was
    on: those numbers mean nothing on the new one.
    """
    if cfg.forge not in ("github", "forgejo"):
        raise ForgeConfigError(f"Unknown forge {cfg.forge!r}")
    repo = validate_repository(cfg.repository) if cfg.repository.strip() else ""
    if cfg.enabled and not repo:
        raise ForgeConfigError("Set the repository before turning reporting on")
    base = ""
    if cfg.forge == "forgejo" and (cfg.enabled or cfg.base_url.strip()):
        base = validate_base_url(cfg.forge, cfg.base_url, settings.issue_report_allowed_hosts)
    clean = ReportingConfig(enabled=cfg.enabled, forge=cfg.forge, base_url=base, repository=repo)

    before = await load_config(db)
    stmt = pg_insert(IssueReportSettings).values(
        id=SETTINGS_ROW_ID,
        enabled=clean.enabled,
        forge=clean.forge,
        base_url=clean.base_url,
        repository=clean.repository,
        updated_at=_now(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[IssueReportSettings.id],
        set_={
            "enabled": stmt.excluded.enabled,
            "forge": stmt.excluded.forge,
            "base_url": stmt.excluded.base_url,
            "repository": stmt.excluded.repository,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await db.execute(stmt)
    if (before.forge, before.base_url, before.repository) != (
        clean.forge,
        clean.base_url,
        clean.repository,
    ):
        await db.execute(
            update(FailureFingerprint).values(
                issue_number=None,
                issue_url=None,
                last_posted_at=None,
                attempts=0,
                next_attempt_at=None,
                last_error=None,
            )
        )
    invalidate_cache()
    return clean


async def run_check(
    db: AsyncSession,
    cfg: ReportingConfig,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[Check]:
    """The panel's test button: read + write access, nothing posted.
    Its outcome is logged like a post. The caller commits."""
    try:
        client = make_client(cfg, transport)
    except ForgeConfigError as exc:
        checks = [Check("configuration", False, str(exc))]
    else:
        async with client:
            checks = await client.check()
    ok = all(c.ok for c in checks)
    _log_post(
        db,
        "test",
        ok=ok,
        error=None if ok else "; ".join(f"{c.name}: {c.detail}" for c in checks if not c.ok),
    )
    return checks


async def status_summary(db: AsyncSession) -> dict[str, Any]:
    pending = (
        await db.execute(
            select(func.count())
            .select_from(FailureFingerprint)
            .where(FailureFingerprint.unreported > 0)
        )
    ).scalar_one()
    failing = (
        await db.execute(
            select(func.count())
            .select_from(FailureFingerprint)
            .where(
                and_(FailureFingerprint.unreported > 0, FailureFingerprint.last_error.is_not(None))
            )
        )
    ).scalar_one()
    posts = (
        (
            await db.execute(
                select(IssueReportPost).order_by(IssueReportPost.created_at.desc()).limit(25)
            )
        )
        .scalars()
        .all()
    )
    return {"pending": pending, "failing": failing, "posts": list(posts)}
