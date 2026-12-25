"""Finishing a registered upload whose bytes are in the bucket.

Shared by the /complete routes and the clean-up of stale pending rows, so
an upload ends the same way whichever of them gets to it.
"""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, AttachmentProcessing, Item, User
from . import extraction, queue, storage
from .audit import AuditAction, Via, record

log = logging.getLogger(__name__)


async def finish_upload(
    db: AsyncSession,
    user: User,
    attachment_id: uuid.UUID,
    size_bytes: int,
    *,
    via: Via = "web",
    keep_original: bool = True,
) -> bool:
    """Mark a pending attachment uploaded, commit, and send its jobs.

    ``size_bytes`` is what storage reports for the object; the caller has
    looked. Returns False, changing nothing, when the row is no longer
    pending: completed or deleted since the caller read it. The row stays
    locked until the commit, so of two concurrent calls one finishes the
    upload and the other gets False.
    """
    row = (
        await db.execute(
            select(Attachment, Item)
            .join(Item, Item.id == Attachment.item_id)
            .where(Attachment.id == attachment_id, Attachment.uploaded_at.is_(None))
            .with_for_update(of=Attachment)
            # The caller's session may hold the row as it was before the lock.
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return False
    att, item = row
    att.uploaded_at = datetime.now(UTC)
    att.size_bytes = size_bytes
    # The upload is logged here, when it's confirmed: registering a row is
    # only an intent.
    record(
        db,
        user,
        AuditAction.attachment_upload,
        space_id=item.space_id,
        target_type="attachment",
        target_id=att.id,
        label=att.filename,
        details={
            "item_id": str(item.id),
            "content_type": att.content_type,
            "size_bytes": att.size_bytes,
        },
        via=via,
    )
    jobs = await extraction.mark_for_processing(db, att)
    if keep_original and att.content_type == "application/pdf":
        await _preserve_original(db, att)
    await db.commit()
    await queue.dispatch(jobs)
    return True


async def _preserve_original(db: AsyncSession, att: Attachment) -> None:
    """Snapshot the just-uploaded blob to its `.original` sibling, so any
    later worker rewrite is reversible. PDF-only: nothing rewrites other
    files. Best-effort: a failed snapshot doesn't block the upload."""
    try:
        made = await storage.ensure_original(att.storage_key)
    except Exception:
        made = False
        log.exception(
            "snapshot of original failed for %s; row stays without "
            "original_preserved_at and Restore stays unavailable",
            att.id,
        )
    if not made:
        return
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(
            attachment_id=att.id,
            original_preserved_at=now,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id],
            set_={"original_preserved_at": now, "updated_at": now},
        )
    )
