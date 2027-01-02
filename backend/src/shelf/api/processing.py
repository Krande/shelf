"""Admin endpoints for the document processing pipeline.

Surfaces the ``attachment_processing`` table to the SPA: per-bucket
counts (needs OCR / needs outline / OCR queued / conversion failed …),
a paginated listing, and POST endpoints that manually re-enqueue
a row through OCR (Phase B) or outline generation (Phase C).

The extract worker writes the metric columns automatically; this
module is the operator's escape hatch for "extract worker says
needs_ocr is true but never re-fired" or "I want to force a fresh
outline pass on a doc that already has one."

Auth model: same as ``extraction.py`` — every read/write is scoped
to spaces the caller owns.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import case, delete, func, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..auth.deps import get_current_user
from ..auth.roles import require_admin
from ..auth.spaces import SPACE_ROLE_EDITOR, readable_space_ids, require_space_role
from ..db import get_session
from ..models import (
    Attachment,
    AttachmentDerivation,
    AttachmentProcessing,
    ExtractionStatus,
    Item,
    Space,
    User,
)
from ..services import conversion, queue, storage
from ..services.audit import AuditAction, record
from .attachments import REMOVABLE_KINDS

log = logging.getLogger(__name__)

router = APIRouter(tags=["processing"])


async def _audit(
    db: AsyncSession,
    user: User,
    action: AuditAction,
    att: Attachment,
    details: dict[str, Any] | None = None,
) -> None:
    """Log a processing action against the attachment. Rides the
    handler's own commit; the item is already in the identity map from
    `_resolve_pdf`."""
    item = await db.get(Item, att.item_id)
    record(
        db,
        user,
        action,
        space_id=item.space_id if item else None,
        target_type="attachment",
        target_id=att.id,
        label=att.filename,
        details=details,
    )


# Processing-bucket keys. Same vocabulary as the schema's *_status
# columns plus aggregate views. ``not_assessed`` covers attachments
# the extract worker hasn't read yet although their PDF is there, or
# whose conversion never started.
ProcessingFilter = Literal[
    "needs_ocr",
    "needs_outline",
    "ocr_queued",
    "ocr_running",
    "ocr_done",
    "ocr_failed",
    "outline_queued",
    "outline_running",
    "outline_done",
    "outline_failed",
    "convert_queued",
    "convert_running",
    "convert_failed",
    "not_assessed",
    "all",
]


class ProcessingStats(BaseModel):
    """Counts of documents (PDFs and the files shelf converts to one) in
    each processing bucket.

    Every document is in one stage, so ``total_pdfs`` is the sum of
    ``assessed``, ``not_assessed``, ``convert_queued``,
    ``convert_running`` and ``convert_failed``. A file whose conversion
    waits, runs or failed is counted there only, also when it was read
    before. The five ocr_* counts sum to ``total_pdfs`` too, and so do
    the outline_* ones; needs_ocr / needs_outline overlap any state."""

    needs_ocr: int
    needs_outline: int
    ocr_untouched: int
    ocr_queued: int
    ocr_running: int
    ocr_done: int
    ocr_failed: int
    outline_untouched: int
    outline_queued: int
    outline_running: int
    outline_done: int
    outline_failed: int
    convert_queued: int
    convert_running: int
    convert_failed: int
    assessed: int
    not_assessed: int
    total_pdfs: int


class ProcessingAttachment(BaseModel):
    id: uuid.UUID
    item_id: uuid.UUID
    item_title: str | None
    filename: str
    page_count: int | None
    text_chars: int | None
    chars_per_page: float | None
    alpha_ratio: float | None
    replacement_char_ratio: float | None
    toc_entry_count: int | None
    needs_ocr: bool
    needs_outline: bool
    ocr_status: str
    ocr_engine: str | None
    ocr_completed_at: datetime | None
    outline_status: str
    outline_engine: str | None
    outline_completed_at: datetime | None
    # ``untouched`` for a PDF, which needs no conversion.
    convert_status: str
    convert_error: str | None
    # Whether there is a PDF to OCR or outline: the upload, or a rendering.
    has_pdf: bool
    assessed_at: datetime | None
    progress_done: int | None
    progress_total: int | None


class TriggerResult(BaseModel):
    attachment_id: uuid.UUID
    job: Literal["ocr", "outline"]
    enqueued: bool


def _stage() -> Any:
    """The one stage a document is in; see ``ProcessingStats``. Needs the
    left join on ``AttachmentProcessing``."""
    convert = AttachmentProcessing.convert_status
    return case(
        (AttachmentProcessing.attachment_id.is_(None), "not_assessed"),
        (convert == "queued", "convert_queued"),
        (convert == "running", "convert_running"),
        (convert == "failed", "convert_failed"),
        # The converter made this row; nothing has read the PDF yet.
        (
            (convert == "done") & AttachmentProcessing.assessed_at.is_(None),
            "not_assessed",
        ),
        else_="assessed",
    )


def _scope_filter(stmt: Any, user_id: uuid.UUID) -> Any:
    return stmt.where(
        Space.id.in_(readable_space_ids(user_id)),
        conversion.is_document_clause(),
        Attachment.uploaded_at.is_not(None),
    )


@router.get("/api/me/processing/stats", response_model=ProcessingStats)
async def stats(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> ProcessingStats:
    """Counts of documents in each processing bucket. The
    join is left so attachments without an ``attachment_processing``
    row land in ``not_assessed`` and the user knows their backfill
    is incomplete."""
    # `case` against status for granular OCR/outline buckets. NULL
    # join (no processing row) maps to "untouched" too — that's the
    # default value the worker would write on first contact.
    ocr_bucket = case(
        (AttachmentProcessing.ocr_status == "queued", "queued"),
        (AttachmentProcessing.ocr_status == "running", "running"),
        (AttachmentProcessing.ocr_status == "done", "done"),
        (AttachmentProcessing.ocr_status == "failed", "failed"),
        else_="untouched",
    )
    outline_bucket = case(
        (AttachmentProcessing.outline_status == "queued", "queued"),
        (AttachmentProcessing.outline_status == "running", "running"),
        (AttachmentProcessing.outline_status == "done", "done"),
        (AttachmentProcessing.outline_status == "failed", "failed"),
        else_="untouched",
    )
    stage = _stage()
    stmt = (
        select(
            func.count(Attachment.id).label("total"),
            *(
                func.count(case((stage == name, 1))).label(name)
                for name in (
                    "assessed",
                    "not_assessed",
                    "convert_queued",
                    "convert_running",
                    "convert_failed",
                )
            ),
            func.coalesce(
                func.sum(
                    case(
                        (AttachmentProcessing.needs_ocr.is_(True), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("needs_ocr"),
            func.coalesce(
                func.sum(
                    case(
                        (AttachmentProcessing.needs_outline.is_(True), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("needs_outline"),
            func.coalesce(
                func.sum(case((ocr_bucket == "untouched", 1), else_=0)),
                0,
            ).label("ocr_untouched"),
            func.coalesce(
                func.sum(case((ocr_bucket == "queued", 1), else_=0)),
                0,
            ).label("ocr_queued"),
            func.coalesce(
                func.sum(case((ocr_bucket == "running", 1), else_=0)),
                0,
            ).label("ocr_running"),
            func.coalesce(
                func.sum(case((ocr_bucket == "done", 1), else_=0)),
                0,
            ).label("ocr_done"),
            func.coalesce(
                func.sum(case((ocr_bucket == "failed", 1), else_=0)),
                0,
            ).label("ocr_failed"),
            func.coalesce(
                func.sum(case((outline_bucket == "untouched", 1), else_=0)),
                0,
            ).label("outline_untouched"),
            func.coalesce(
                func.sum(case((outline_bucket == "queued", 1), else_=0)),
                0,
            ).label("outline_queued"),
            func.coalesce(
                func.sum(case((outline_bucket == "running", 1), else_=0)),
                0,
            ).label("outline_running"),
            func.coalesce(
                func.sum(case((outline_bucket == "done", 1), else_=0)),
                0,
            ).label("outline_done"),
            func.coalesce(
                func.sum(case((outline_bucket == "failed", 1), else_=0)),
                0,
            ).label("outline_failed"),
        )
        .select_from(Attachment)
        .join(Item, Item.id == Attachment.item_id)
        .join(Space, Space.id == Item.space_id)
        .outerjoin(
            AttachmentProcessing,
            AttachmentProcessing.attachment_id == Attachment.id,
        )
        .where(
            Space.id.in_(readable_space_ids(user.id)),
            conversion.is_document_clause(),
            Attachment.uploaded_at.is_not(None),
        )
    )
    row = (await db.execute(stmt)).one()
    return ProcessingStats(
        needs_ocr=int(row.needs_ocr),
        needs_outline=int(row.needs_outline),
        ocr_untouched=int(row.ocr_untouched),
        ocr_queued=int(row.ocr_queued),
        ocr_running=int(row.ocr_running),
        ocr_done=int(row.ocr_done),
        ocr_failed=int(row.ocr_failed),
        outline_untouched=int(row.outline_untouched),
        outline_queued=int(row.outline_queued),
        outline_running=int(row.outline_running),
        outline_done=int(row.outline_done),
        outline_failed=int(row.outline_failed),
        convert_queued=row.convert_queued,
        convert_running=row.convert_running,
        convert_failed=row.convert_failed,
        assessed=row.assessed,
        not_assessed=row.not_assessed,
        total_pdfs=row.total,
    )


@router.get(
    "/api/me/processing/attachments",
    response_model=list[ProcessingAttachment],
)
async def list_attachments(
    user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_session)],
    bucket: Annotated[ProcessingFilter, Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ProcessingAttachment]:
    """Paginated list of documents + their processing row.

    Filter via ``bucket`` to match the home-screen counts. ``all``
    returns every document including unassessed ones (with their
    processing fields nulled out)."""
    stmt = (
        select(
            Attachment,
            Item.data["title"].astext.label("item_title"),
            AttachmentProcessing,
        )
        .join(Item, Item.id == Attachment.item_id)
        .join(Space, Space.id == Item.space_id)
        .outerjoin(
            AttachmentProcessing,
            AttachmentProcessing.attachment_id == Attachment.id,
        )
    )
    stmt = _scope_filter(stmt, user.id)

    if bucket == "needs_ocr":
        stmt = stmt.where(AttachmentProcessing.needs_ocr.is_(True))
    elif bucket == "needs_outline":
        stmt = stmt.where(AttachmentProcessing.needs_outline.is_(True))
    elif bucket == "ocr_queued":
        stmt = stmt.where(AttachmentProcessing.ocr_status == "queued")
    elif bucket == "ocr_running":
        stmt = stmt.where(AttachmentProcessing.ocr_status == "running")
    elif bucket == "ocr_done":
        stmt = stmt.where(AttachmentProcessing.ocr_status == "done")
    elif bucket == "ocr_failed":
        stmt = stmt.where(AttachmentProcessing.ocr_status == "failed")
    elif bucket == "outline_queued":
        stmt = stmt.where(AttachmentProcessing.outline_status == "queued")
    elif bucket == "outline_running":
        stmt = stmt.where(AttachmentProcessing.outline_status == "running")
    elif bucket == "outline_done":
        stmt = stmt.where(AttachmentProcessing.outline_status == "done")
    elif bucket == "outline_failed":
        stmt = stmt.where(AttachmentProcessing.outline_status == "failed")
    elif bucket != "all":
        stmt = stmt.where(_stage() == bucket)

    stmt = stmt.order_by(Attachment.uploaded_at.desc()).limit(limit).offset(offset)
    rows = (await db.execute(stmt)).all()
    rendered = await conversion.latest_convert_keys(
        db, [att.id for att, _title, _proc in rows]
    )
    out: list[ProcessingAttachment] = []
    for att, item_title, proc in rows:
        out.append(
            ProcessingAttachment(
                id=att.id,
                item_id=att.item_id,
                item_title=item_title,
                filename=att.filename,
                page_count=proc.page_count if proc else None,
                text_chars=proc.text_chars if proc else None,
                chars_per_page=proc.chars_per_page if proc else None,
                alpha_ratio=proc.alpha_ratio if proc else None,
                replacement_char_ratio=(
                    proc.replacement_char_ratio if proc else None
                ),
                toc_entry_count=proc.toc_entry_count if proc else None,
                needs_ocr=bool(proc.needs_ocr) if proc else False,
                needs_outline=bool(proc.needs_outline) if proc else False,
                ocr_status=proc.ocr_status if proc else "untouched",
                ocr_engine=proc.ocr_engine if proc else None,
                ocr_completed_at=proc.ocr_completed_at if proc else None,
                outline_status=proc.outline_status if proc else "untouched",
                outline_engine=proc.outline_engine if proc else None,
                outline_completed_at=(
                    proc.outline_completed_at if proc else None
                ),
                convert_status=proc.convert_status if proc else "untouched",
                convert_error=proc.convert_error if proc else None,
                has_pdf=(
                    att.id in rendered
                    or conversion.is_pdf(att.content_type, att.filename)
                ),
                assessed_at=proc.assessed_at if proc else None,
                progress_done=proc.progress_done if proc else None,
                progress_total=proc.progress_total if proc else None,
            )
        )
    return out


async def _resolve_pdf(
    db: AsyncSession, user: User, attachment_id: uuid.UUID
) -> Attachment:
    """Auth + content-type gate shared by both manual triggers."""
    att = await db.get(Attachment, attachment_id)
    if att is None or att.uploaded_at is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    item = await db.get(Item, att.item_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    space = await db.get(Space, item.space_id)
    # Both callers of this helper trigger work (OCR, outline), so editor
    # rather than viewer.
    await require_space_role(
        db, space, user.id, SPACE_ROLE_EDITOR, label="Attachment not found"
    )
    if await conversion.pdf_base_key(db, att) is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Only PDFs (uploaded or converted) support post-extraction "
            "processing",
        )
    return att


async def _set_status_queued(
    db: AsyncSession, aid: uuid.UUID, field: Literal["ocr", "outline"]
) -> None:
    """UPSERT ``attachment_processing`` to mark ``{field}_status='queued'``.

    The row may not exist yet (extract worker hasn't run); create
    a stub so the listing can show "manually triggered" before the
    worker even gets there."""
    now = datetime.now(UTC)
    # Explicitly dict[str, Any]: inferred from the initialisers these would be
    # dict[str, UUID | datetime], and the status strings assigned below would
    # not fit.
    base: dict[str, Any] = {"attachment_id": aid, "created_at": now, "updated_at": now}
    set_: dict[str, Any] = {"updated_at": now}
    if field == "ocr":
        base["ocr_status"] = "queued"
        set_["ocr_status"] = "queued"
        # Don't pre-fill the engine label here — the worker writes its
        # own versioned identifier when the run actually starts (see
        # shelf.worker.ocr._engine_label). Pre-filling with a stale
        # tag would mislead the UI between trigger and pickup.
    else:
        base["outline_status"] = "queued"
        set_["outline_status"] = "queued"
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(**base)
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id],
            set_=set_,
        )
    )


@router.post(
    "/api/attachments/{attachment_id}/processing/ocr",
    response_model=TriggerResult,
)
async def trigger_ocr(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TriggerResult:
    """Force-enqueue an OCR job for one attachment, bypassing the
    automatic ``needs_ocr`` heuristic. Use this to retry a
    ``failed`` row, or to re-OCR a doc whose previous run didn't
    actually fix the text layer (handwriting, exotic scripts)."""
    att = await _resolve_pdf(db, user, attachment_id)
    await _set_status_queued(db, att.id, "ocr")
    await _audit(db, user, AuditAction.processing_ocr, att, {"engine": "cpu"})
    await db.commit()
    enqueued = await queue.publish_ocr(att.id)
    return TriggerResult(attachment_id=att.id, job="ocr", enqueued=enqueued)


class RestoreOriginalResult(BaseModel):
    attachment_id: uuid.UUID
    restored: bool


class CancelRequest(BaseModel):
    job: Literal["ocr", "outline"]


class CancelResult(BaseModel):
    attachment_id: uuid.UUID
    job: Literal["ocr", "outline"]
    previous_status: str
    cancelled: bool


@router.post(
    "/api/attachments/{attachment_id}/processing/restore_original",
    response_model=RestoreOriginalResult,
)
async def restore_original(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> RestoreOriginalResult:
    """Go back to the file as uploaded, for everyone who can read it.

    Deletes every OCR and outline copy, rows and objects. A converted
    upload keeps its rendering, which is its only PDF, and highlights and
    notes aren't touched. Where an older version rewrote the upload in
    place, the bytes it preserved are copied back over it first; that
    copy stays.

    Both statuses become ``cancelled``: a run under way drops its result,
    and the extraction sent from here, which reads the upload's own text
    again, starts neither job. Asking for one by hand still does.

    404 when there is nothing to undo, 502 or 503 when storage fails. The
    copies and the statuses are then as they were.
    """
    att = await _resolve_pdf(db, user, attachment_id)
    try:
        copied_back = await storage.restore_from_original(att.storage_key)
    except storage.StorageUnavailableError as e:
        log.warning("restore: no answer about the original of %s: %s", att.id, e)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Object storage can't be reached; try again later",
        ) from e
    except Exception as e:
        log.warning("restore: copying the original of %s failed: %s", att.id, e)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            "Could not copy the original in the object store",
        ) from e

    # Pending until the text has been read again. The attachment comes before
    # its processing row, as in extraction, which writes back the statuses it
    # read: a restore waits here until one that is about to has committed.
    found = await db.scalar(
        update(Attachment)
        .where(Attachment.id == att.id)
        .values(extraction_status=ExtractionStatus.pending.value)
        .returning(Attachment.id)
    )
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    # The statuses before the copies: this locks the processing row, so a
    # worker has either added its copy by now, and it is deleted below, or
    # finds its job cancelled.
    now = datetime.now(UTC)
    reset: dict[str, Any] = {
        "ocr_status": "cancelled",
        "ocr_engine": None,
        "ocr_completed_at": None,
        "outline_status": "cancelled",
        "outline_engine": None,
        "outline_completed_at": None,
        "outline_json": null(),
        "progress_done": None,
        "progress_total": None,
        "updated_at": now,
    }
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(attachment_id=att.id, created_at=now, **reset)
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id], set_=reset
        )
    )
    removed = (
        await db.execute(
            delete(AttachmentDerivation)
            .where(
                AttachmentDerivation.attachment_id == att.id,
                AttachmentDerivation.kind.in_(REMOVABLE_KINDS),
            )
            .returning(AttachmentDerivation.storage_key)
        )
    ).scalars().all()
    if not copied_back and not removed:
        await db.rollback()
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Already shown as uploaded; nothing to restore"
        )
    await _audit(db, user, AuditAction.processing_restore, att)
    await db.commit()

    # Sent before the objects are deleted, which can take long when storage
    # is slow. The rows are gone, so extraction no longer finds the copies.
    await queue.publish_extract(att.id)
    await storage.delete_objects(removed)
    return RestoreOriginalResult(attachment_id=att.id, restored=True)


@router.post(
    "/api/attachments/{attachment_id}/processing/cancel",
    response_model=CancelResult,
)
async def cancel_processing(
    attachment_id: uuid.UUID,
    payload: CancelRequest,
    user: Annotated[User, Depends(get_current_user)],
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> CancelResult:
    """Mark a queued or running OCR / outline job as cancelled.

    Semantics depend on what the worker is doing right now:

    * ``queued`` — the worker hasn't picked the message up yet. It
      will read the cancelled status when it does and short-circuit
      without any heavy work.
    * ``running`` — the worker is mid-Tesseract/Marker call. Python
      threadpools can't interrupt synchronous C code; the thread
      runs to completion but the worker's post-write status check
      drops the result. The row goes ``cancelled`` immediately
      from the user's perspective; the wasted CPU is the cost of
      ``cancel`` not being a real interrupt.
    * anything else (``untouched`` / ``done`` / ``failed`` /
      ``cancelled``) — there's nothing in flight so the call is a
      no-op; we still return 200 with ``cancelled=False`` so the
      SPA can confirm and refresh.
    """
    att = await _resolve_pdf(db, user, attachment_id)
    proc = await db.get(AttachmentProcessing, att.id)
    field = "ocr_status" if payload.job == "ocr" else "outline_status"
    prev = getattr(proc, field) if proc else "untouched"
    if prev not in ("queued", "running"):
        return CancelResult(
            attachment_id=att.id,
            job=payload.job,
            previous_status=prev,
            cancelled=False,
        )
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(
            attachment_id=att.id,
            **{field: "cancelled"},
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id],
            set_={field: "cancelled", "updated_at": now},
        )
    )
    await _audit(
        db,
        user,
        AuditAction.processing_cancel,
        att,
        {"job": payload.job, "previous_status": prev},
    )
    await db.commit()
    return CancelResult(
        attachment_id=att.id,
        job=payload.job,
        previous_status=prev,
        cancelled=True,
    )


@router.post(
    "/api/attachments/{attachment_id}/processing/ocr_gpu",
    response_model=TriggerResult,
)
async def trigger_ocr_gpu(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TriggerResult:
    """Force-enqueue a GPU-tier OCR job (olmOCR / Qwen2.5-VL-7B).

    Same shape as the Tesseract trigger but routes to the GPU
    consumer. Use this for hard documents where Tesseract's text
    layer is sparse or wrong: complex layouts, embedded math,
    multi-column papers, scans with mixed languages — the kinds of
    PDFs vision-language OCR handles that classical OCR doesn't.

    The row's ``ocr_status`` field is shared between engines, so
    Cancel and Restore continue to work whichever engine is active.
    """
    att = await _resolve_pdf(db, user, attachment_id)
    await _set_status_queued(db, att.id, "ocr")
    await _audit(db, user, AuditAction.processing_ocr, att, {"engine": "gpu"})
    await db.commit()
    enqueued = await queue.publish_ocr_gpu(att.id)
    return TriggerResult(
        attachment_id=att.id, job="ocr", enqueued=enqueued
    )


@router.post(
    "/api/attachments/{attachment_id}/processing/outline",
    response_model=TriggerResult,
)
async def trigger_outline(
    attachment_id: uuid.UUID,
    user: Annotated[User, Depends(get_current_user)],
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_session)],
) -> TriggerResult:
    """Force-enqueue an outline-generation job. The Phase C worker
    consumes this; if no outline worker is running the row stays
    ``outline_status='queued'`` durably so the GPU pod picks it up
    when it comes online."""
    att = await _resolve_pdf(db, user, attachment_id)
    await _set_status_queued(db, att.id, "outline")
    await _audit(db, user, AuditAction.processing_outline, att)
    await db.commit()
    enqueued = await queue.publish_outline(att.id)
    return TriggerResult(
        attachment_id=att.id, job="outline", enqueued=enqueued
    )
