"""Finishing a registered upload whose bytes are in the bucket.

Shared by the /complete routes and the clean-up of stale pending rows, so
an upload ends the same way whichever of them gets to it.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, Item, User
from . import extraction, queue
from .audit import AuditAction, Via, record


async def finish_upload(
    db: AsyncSession,
    user: User,
    attachment_id: uuid.UUID,
    size_bytes: int,
    *,
    via: Via = "web",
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
    await db.commit()
    await queue.dispatch(jobs)
    return True
