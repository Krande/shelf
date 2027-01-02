"""What a worker may write once its job has been called off.

``cancelled`` is set by the API only: by Cancel, and by restoring the
upload, which also deletes the OCR and outline copies. A worker compares
the status before it stores a result, but the status can change right
after that. So both worker backends (direct SQL and ``/api/v1/worker``)
write through here, where the processing row is locked before the write: a status
change is either seen, or waits until the worker's write is committed.

The attachment is locked before the processing row, here as everywhere
that takes both. Deleting an attachment locks it and then cascades to the
processing row, which may have appeared only after the delete began.

The status alone isn't enough once the job has been asked for again: a run
from before the restore then finds ``queued``, ``running`` or ``done``. So
what was made from a copy that is gone by now is refused as well.

The callers commit.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Attachment, AttachmentDerivation, AttachmentProcessing

CANCELLED = "cancelled"

# The jobs that can be cancelled. Each one's columns, and the kind of the
# copies it makes, start with this name.
CANCELLABLE = ("ocr", "outline")


async def _lock_attachment(db: AsyncSession, aid: uuid.UUID) -> bool:
    """Keep the attachment until the transaction ends. False when it is gone.

    A key-share lock: it holds off a delete only, not an update of the row.
    """
    found = await db.scalar(
        select(Attachment.id)
        .where(Attachment.id == aid)
        .with_for_update(read=True, key_share=True)
    )
    return found is not None


async def _locked_statuses(db: AsyncSession, aid: uuid.UUID) -> dict[str, str]:
    row = (
        await db.execute(
            select(
                AttachmentProcessing.ocr_status, AttachmentProcessing.outline_status
            )
            .where(AttachmentProcessing.attachment_id == aid)
            .with_for_update()
        )
    ).one_or_none()
    return {} if row is None else {"ocr": row[0], "outline": row[1]}


async def _has_pdf(db: AsyncSession, aid: uuid.UUID, key: str) -> bool:
    """Whether ``key`` is still the upload or one of its copies. Asked with
    the processing row locked, which a restore takes before it deletes."""
    found = await db.scalar(
        select(
            or_(
                exists().where(Attachment.id == aid, Attachment.storage_key == key),
                exists().where(
                    AttachmentDerivation.attachment_id == aid,
                    AttachmentDerivation.storage_key == key,
                ),
            )
        )
    )
    return bool(found)


async def may_store_copy(
    db: AsyncSession, aid: uuid.UUID, kind: str, parent_storage_key: str
) -> bool:
    """Whether a finished run may still add its copy, made from
    ``parent_storage_key``; the answer holds until the caller's transaction
    ends."""
    if not await _lock_attachment(db, aid):
        return False
    if (await _locked_statuses(db, aid)).get(kind) == CANCELLED:
        return False
    return await _has_pdf(db, aid, parent_storage_key)


async def write_worker_fields(
    db: AsyncSession,
    aid: uuid.UUID,
    fields: dict[str, Any],
    parent_storage_key: str | None = None,
) -> None:
    """UPSERT what a worker reports, leaving a cancelled job cancelled.

    A report that moves a cancelled job to another status is dropped with
    everything else it says about that job. The one exception is the outline
    queued after a finished OCR run: that is a new job, unless the OCR was
    called off meanwhile.

    With ``parent_storage_key``, the PDF the run reads, the whole report is
    dropped when that is gone. The status then belongs to whatever came
    after: the restore, or a newer request. So is a report about an
    attachment that is gone.
    """
    if not await _lock_attachment(db, aid):
        return
    statuses = await _locked_statuses(db, aid)
    if parent_storage_key is not None and not await _has_pdf(
        db, aid, parent_storage_key
    ):
        return
    for job in CANCELLABLE:
        new = fields.get(f"{job}_status")
        if new is None or statuses.get(job) != CANCELLED:
            continue
        if job == "outline" and new == "queued" and statuses["ocr"] != CANCELLED:
            continue
        fields = {k: v for k, v in fields.items() if not k.startswith(f"{job}_")}
    if not fields:
        return
    now = datetime.now(UTC)
    await db.execute(
        pg_insert(AttachmentProcessing)
        .values(attachment_id=aid, created_at=now, updated_at=now, **fields)
        .on_conflict_do_update(
            index_elements=[AttachmentProcessing.attachment_id],
            set_={**fields, "updated_at": now},
        )
    )
