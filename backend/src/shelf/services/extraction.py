"""Helpers tying attachment lifecycle into the extraction pipeline.

Sits between the API and the queue: callers hand in an Attachment
that's just been uploaded, this module decides what the worker should
do with it and returns the job for the caller to dispatch after its
commit. A PDF goes straight to extraction;
anything ``services.conversion`` can render goes to the convert worker
first, which chains into extraction once the PDF exists. The row's
`extraction_status` records that the work is due, but workers only act
on messages: if NATS isn't reachable the row stays `pending` until a
rescan or the backfill script publishes its job again.
"""

from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, AttachmentProcessing, ExtractionStatus
from . import conversion, queue

PDF_CONTENT_TYPE = conversion.PDF_CONTENT_TYPE


async def mark_for_processing(
    db: AsyncSession, attachment: Attachment
) -> list[queue.Job]:
    """Set the row's extraction_status and return the jobs it needs.

    Only mutates rows; publishes nothing. The caller commits, then
    hands the result to ``queue.dispatch``: a job published before the
    commit can reach a worker that does not see the row yet. Keeping
    the status decision in one helper keeps every upload path (SPA
    cookie auth, token auth, bulk import) in lock-step so a future
    status value can't drift between them.
    """
    if conversion.is_pdf(attachment.content_type, attachment.filename):
        attachment.extraction_status = ExtractionStatus.pending.value
        return [queue.Job("extract", attachment.id)]
    if conversion.is_convertible(attachment):
        # Pending, not skipped: there will be text to extract once the
        # convert worker has produced the PDF and chained the job.
        attachment.extraction_status = ExtractionStatus.pending.value
        await mark_convert_queued(db, attachment)
        return [queue.Job("convert", attachment.id)]
    attachment.extraction_status = ExtractionStatus.skipped.value
    return []


async def mark_convert_queued(db: AsyncSession, attachment: Attachment) -> None:
    """UPSERT ``convert_status='queued'``, clearing a previous run's error."""
    # Flushed first so the processing row's FK has an attachment to point
    # at when the caller added the attachment in this same session.
    await db.flush()
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(
            attachment_id=attachment.id,
            convert_status="queued",
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id],
            set_={
                "convert_status": "queued",
                "convert_error": None,
                "updated_at": now,
            },
        )
    )
