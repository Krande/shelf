"""Finishing a registered upload whose bytes are in the bucket.

Shared by the /complete routes and the clean-up of stale pending rows, so
an upload ends the same way whichever of them gets to it.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import obstore
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session_factory
from ..models import Attachment, Item, User
from . import extraction, queue, storage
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


@asynccontextmanager
async def stored_for_new_row(
    db: AsyncSession, key: str, body: bytes, *, existing_item_id: uuid.UUID | None
) -> AsyncIterator[None]:
    """Store ``body`` at the new ``key``, then commit the row that the block
    adds to name it. The object is deleted again when it is certain that
    the row wasn't written::

        async with stored_for_new_row(db, key, body, existing_item_id=item.id):
            db.add(att)

    A commit can fail after it went through, by a lost connection. The
    object then stays, unless the database refused the row or the item,
    one that was there before this transaction, is gone.
    ``scripts.storage_report`` finds what is left over.
    """
    committing = False
    try:
        await obstore.put_async(storage.get_store(), key, body)
        yield
        # What the database refuses, it refuses here.
        await db.flush()
        committing = True
        await db.commit()
    except BaseException as e:  # a cancelled request too
        if (
            not committing
            or isinstance(e, IntegrityError)
            or await _is_gone(existing_item_id)
        ):
            # Before the rollback, which fails on a lost connection.
            await storage.discard_objects([key])
        with contextlib.suppress(Exception):
            await db.rollback()
        raise


async def _is_gone(item_id: uuid.UUID | None) -> bool:
    if item_id is None:
        return False
    try:
        async with asyncio.timeout(storage.LOOKUP_TIMEOUT_SECONDS):
            async with session_factory() as db:
                return await db.get(Item, item_id) is None
    except Exception:
        return False  # no answer
