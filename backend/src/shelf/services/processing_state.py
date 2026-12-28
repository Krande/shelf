"""What a worker may write once its job has been called off.

``cancelled`` is set by the API only: by Cancel, and by restoring the
upload, which also deletes the OCR and outline copies. A worker compares
the status before it stores a result, but the status can change right
after that. So both worker backends (direct SQL and ``/api/v1/worker``)
write through here, where the processing row is locked first: a status
change is either seen, or waits until the worker's write is committed.

The callers commit.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AttachmentProcessing

CANCELLED = "cancelled"

# The jobs that can be cancelled. Each one's columns, and the kind of the
# copies it makes, start with this name.
CANCELLABLE = ("ocr", "outline")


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


async def may_store_copy(db: AsyncSession, aid: uuid.UUID, kind: str) -> bool:
    """Whether a finished run may still add its copy; the answer holds until
    the caller's transaction ends."""
    return (await _locked_statuses(db, aid)).get(kind) != CANCELLED


async def write_worker_fields(
    db: AsyncSession, aid: uuid.UUID, fields: dict[str, Any]
) -> None:
    """UPSERT what a worker reports, leaving a cancelled job cancelled.

    A report that moves a cancelled job to another status is dropped with
    everything else it says about that job. The one exception is the outline
    queued after a finished OCR run: that is a new job, unless the OCR was
    called off meanwhile.
    """
    statuses = await _locked_statuses(db, aid)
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
