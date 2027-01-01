"""Which items a `?tag=` filter keeps, for every search that has one."""

import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import ColumnElement, select

from ..models import Item, ItemTag, Tag


def wanted_tags(names: Iterable[str] | None) -> list[str]:
    """The names to filter by: trimmed, blank ones ignored."""
    return [name.strip() for name in names or () if name.strip()]


def has_tag(name: str, space_ids: Sequence[uuid.UUID]) -> ColumnElement[bool]:
    """The item carries the tag, compared without case (the column is
    CITEXT). Only tags belonging to `space_ids` count: every space the
    caller is searching, since an inherited item carries the tags of the
    space it lives in. One condition per tag, so several are all required.
    """
    return (
        select(ItemTag.item_id)
        .join(Tag, Tag.id == ItemTag.tag_id)
        .where(
            ItemTag.item_id == Item.id,
            Tag.space_id.in_(space_ids),
            Tag.name == name,
        )
        .exists()
    )
