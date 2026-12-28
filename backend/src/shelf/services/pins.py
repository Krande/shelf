"""Which of a space's standard pins apply right now.

A pin row outlives the state it was made in, on purpose: trashing the
pinned document, unsubscribing from the space it lives in or filing it
under another standard leaves the row, so undoing that brings the choice
back. Until then there is nothing to show in place of the editions the
pin would hide, so it must not hide them.
"""

import uuid
from collections.abc import Sequence

from sqlalchemy import Select, and_, select

from ..models import Item, SpaceStandardPin, StandardRevision


def effective_pins(
    space_id: uuid.UUID, sources: Sequence[uuid.UUID]
) -> Select[tuple[SpaceStandardPin]]:
    """The pins of `space_id` whose document is active, lives in one of
    `sources` (the space's `item_source_space_ids`) and is still an
    edition of the pinned family.

    `StandardRevision` and `Item` are joined in, for callers that add
    columns of theirs.
    """
    return (
        select(SpaceStandardPin)
        .join(
            StandardRevision,
            and_(
                StandardRevision.item_id == SpaceStandardPin.item_id,
                StandardRevision.family_id == SpaceStandardPin.family_id,
            ),
        )
        .join(Item, Item.id == SpaceStandardPin.item_id)
        .where(
            SpaceStandardPin.space_id == space_id,
            Item.deleted_at.is_(None),
            Item.space_id.in_(sources),
        )
    )
