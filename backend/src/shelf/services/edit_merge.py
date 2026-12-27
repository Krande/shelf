"""Merging an edit into what somebody else saved while it was being made.

A form holds the state it was opened on. Sent along with the save, that
tells what this person changed from what was merely loaded, so changes to
different fields can both stand and only one field changed two ways needs
a person to decide.
"""

from typing import Any

MISSING: Any = object()


def merge_edit(
    base: dict[str, Any], edited: dict[str, Any], current: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """`current` with the changes from `base` to `edited` applied.

    Also returns the fields changed both here and in `current`, to
    different values; the merge is only meant to be saved without any. A
    field that already holds the edited value is not one of them, so
    sending a save again after a lost answer is harmless.
    """
    merged = dict(current)
    conflicts: list[str] = []
    for key in sorted(base.keys() | edited.keys()):
        old, new, now = (d.get(key, MISSING) for d in (base, edited, current))
        if new == old or new == now:
            continue
        if now != old:
            conflicts.append(key)
        elif new is MISSING:
            merged.pop(key, None)
        else:
            merged[key] = new
    return merged, conflicts
