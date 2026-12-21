"""NATS JetStream publisher for background jobs.

The API uses this to enqueue work the worker pod consumes. Today
that's just `extract_text` over PDF attachments; the same module is
the natural home for any future job kind (OCR re-run, thumbnail,
cite-key reindex…).

Design notes:

- One JetStream stream `shelf-jobs` covers all subjects under
  `shelf.jobs.>`. WorkQueue retention so a single consumer drains
  each message exactly once and JetStream auto-purges acked work.
- A single shared connection is held in module state and re-used
  across requests. We don't pool — `nats-py` already multiplexes
  publishes over the one TCP connection.
- When `settings.nats_url` is empty, every publish is a no-op. This
  is what dev (no compose service) and tests (no NATS fixture) rely
  on — the API stays usable without the queue, the row stays
  `pending`, and the backfill script catches up later.
- Failures to publish (including failing to connect) are logged and
  reported as ``False``, never raised, so upload completion is never
  blocked by queue-side trouble; durable state lives in the database
  column.
- Jobs are published only after the transaction that makes the row
  ready has committed. A worker that receives the job first would
  otherwise read the row before it is visible. Callers collect
  ``Job`` values while mutating rows and hand them to ``dispatch``
  after ``commit()``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .. import config

if TYPE_CHECKING:
    from nats.aio.client import Client as NatsClient
    from nats.js import JetStreamContext

log = logging.getLogger(__name__)

STREAM_NAME = "shelf-jobs"
STREAM_SUBJECTS = ["shelf.jobs.>"]
SUBJECT_EXTRACT = "shelf.jobs.attachment.extract"
SUBJECT_OCR = "shelf.jobs.attachment.ocr"
SUBJECT_OCR_GPU = "shelf.jobs.attachment.ocr.gpu"
SUBJECT_OUTLINE = "shelf.jobs.attachment.outline"
SUBJECT_CONVERT = "shelf.jobs.attachment.convert"

# Bound how long one publish can stall a request on an unreachable
# server: one TCP attempt gets CONNECT_TIMEOUT_SECONDS, nats-py's
# retries all together CONNECT_DEADLINE_SECONDS. After a failed
# connect, publishes return False at once for CONNECT_RETRY_AFTER_SECONDS.
CONNECT_TIMEOUT_SECONDS = 2.0
CONNECT_DEADLINE_SECONDS = 3.0
CONNECT_RETRY_AFTER_SECONDS = 5.0

_nc: NatsClient | None = None
_js: JetStreamContext | None = None
# Serialises connecting, so concurrent first publishes share one client
# instead of each opening (and leaking) their own.
_connect_lock = asyncio.Lock()
_last_connect_failure: float | None = None


async def _connect(deadline: float | None = None) -> JetStreamContext | None:
    """Lazy-connect the shared NATS client + JetStream context.

    Returns None when no URL is configured — callers must treat that
    as "don't publish, no-op." Keeping the import inside the function
    means modules that never reach this path (most of the API) don't
    pay the nats-py import cost.

    ``deadline`` caps how long opening a connection may take. nats-py
    otherwise retries an unreachable server for minutes before giving
    up, which is right for the worker's startup but would hold an API
    request open for as long. Raises when connecting fails.
    """
    global _nc, _js
    if _js is not None and _nc is not None and not _nc.is_closed:
        return _js
    url = config.settings.nats_url
    if not url:
        return None
    async with _connect_lock:
        # Another caller may have connected while this one waited.
        if _js is not None and _nc is not None and not _nc.is_closed:
            return _js
        if deadline is None:
            return await _open(url)
        return await asyncio.wait_for(_open(url), deadline)


async def _log_error(e: Exception) -> None:
    # nats-py's default callback logs a full traceback per attempt.
    log.warning("nats: %s: %s", type(e).__name__, e)


async def _open(url: str) -> JetStreamContext:
    """Open a fresh client, replacing a closed one. Caller holds the lock."""
    global _nc, _js
    import nats
    from nats.js.api import RetentionPolicy, StreamConfig

    _nc = None
    _js = None
    nc = await nats.connect(
        url, connect_timeout=CONNECT_TIMEOUT_SECONDS, error_cb=_log_error
    )
    _nc = nc
    _js = nc.jetstream()
    # Idempotent stream assertion — first publisher to start wins,
    # everyone else lands on the existing stream untouched.
    try:
        await _js.add_stream(
            StreamConfig(
                name=STREAM_NAME,
                subjects=STREAM_SUBJECTS,
                retention=RetentionPolicy.WORK_QUEUE,
            )
        )
    except Exception as e:
        log.debug("stream-assert noop (likely already exists): %s", e)
    return _js


async def publish_extract(attachment_id: uuid.UUID) -> bool:
    """Enqueue a body-text extraction job for `attachment_id`.

    Returns True on a successful publish, False on no-op (no URL) or
    failure. Caller is expected not to gate user-visible work on the
    return value — the row's `extraction_status='pending'` is the
    durable signal; this just wakes the worker.
    """
    return await _publish(SUBJECT_EXTRACT, attachment_id)


async def publish_ocr(attachment_id: uuid.UUID) -> bool:
    """Enqueue an OCR (Phase B) job for `attachment_id`. Caller has
    already set `attachment_processing.ocr_status='queued'` so the
    row is the durable signal even if NATS is down."""
    return await _publish(SUBJECT_OCR, attachment_id)


async def publish_ocr_gpu(attachment_id: uuid.UUID) -> bool:
    """Enqueue a GPU-tier OCR job (olmOCR / Qwen2.5-VL-7B). Same
    durability story as ``publish_ocr``: caller has set
    ``ocr_status='queued'`` so even if NATS is down the row is the
    truth and any worker that reconnects drains the backlog."""
    return await _publish(SUBJECT_OCR_GPU, attachment_id)


async def publish_outline(attachment_id: uuid.UUID) -> bool:
    """Enqueue an outline-generation (Phase C) job. The handler is
    the GPU worker pod (Marker); if it isn't running the row's
    `outline_status='queued'` is the durable signal — JetStream
    holds the message and the next time the consumer subscribes
    it'll drain the backlog."""
    return await _publish(SUBJECT_OUTLINE, attachment_id)


async def publish_convert(attachment_id: uuid.UUID) -> bool:
    """Enqueue a render-to-PDF job for a non-PDF upload (Word,
    PowerPoint, an image, …). Caller has set
    ``convert_status='queued'``; the worker chains into extraction once
    the PDF exists."""
    return await _publish(SUBJECT_CONVERT, attachment_id)


async def _publish(subject: str, attachment_id: uuid.UUID) -> bool:
    """Publish one job. Never raises: False on no-op or any failure."""
    global _last_connect_failure
    if not config.settings.nats_url:
        return False
    if (
        _last_connect_failure is not None
        and time.monotonic() - _last_connect_failure
        < CONNECT_RETRY_AFTER_SECONDS
    ):
        log.warning(
            "publish %s skipped for %s: queue unreachable", subject, attachment_id
        )
        return False
    payload = json.dumps({"attachment_id": str(attachment_id)}).encode("utf-8")
    try:
        js = await _connect(deadline=CONNECT_DEADLINE_SECONDS)
    except Exception:
        _last_connect_failure = time.monotonic()
        log.exception(
            "queue connect failed; %s not published for %s", subject, attachment_id
        )
        return False
    _last_connect_failure = None
    if js is None:
        return False
    try:
        await js.publish(subject, payload)
        return True
    except Exception:
        log.exception("publish %s failed for %s", subject, attachment_id)
        return False


JobKind = Literal["extract", "convert", "ocr", "ocr_gpu", "outline"]


@dataclass(frozen=True)
class Job:
    """A job to publish once the transaction that prepared it commits."""

    kind: JobKind
    attachment_id: uuid.UUID


async def dispatch(jobs: Iterable[Job]) -> int:
    """Publish ``jobs``; call only after the DB commit succeeded.

    Never raises. Returns how many were published; the rest stay
    pending in the database for a rescan or the backfill script.
    """
    publishers = {
        "extract": publish_extract,
        "convert": publish_convert,
        "ocr": publish_ocr,
        "ocr_gpu": publish_ocr_gpu,
        "outline": publish_outline,
    }
    sent = 0
    for job in jobs:
        if await publishers[job.kind](job.attachment_id):
            sent += 1
    return sent


def status() -> str:
    """Queue state for readiness reporting, from what is already known.

    Never connects, so a probe stays cheap while the server is down.
    ``disabled``: no URL configured. ``idle``: nothing published yet,
    so no connection opened. ``connected``. ``unreachable``: the last
    connect failed, or the connection is lost and reconnecting.
    """
    if not config.settings.nats_url:
        return "disabled"
    if _nc is not None and _nc.is_connected:
        return "connected"
    if _nc is not None or _last_connect_failure is not None:
        return "unreachable"
    return "idle"


async def close() -> None:
    """Tear down the shared connection on app shutdown."""
    global _nc, _js, _last_connect_failure
    nc = _nc
    _nc = None
    _js = None
    _last_connect_failure = None
    if nc is not None and not nc.is_closed:
        try:
            await nc.drain()
        except Exception:
            log.exception("nats drain failed")
