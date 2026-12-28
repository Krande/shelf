/** Opening the item form on an item, and writing back what it submits. */

import { addItemToCollection, removeItemFromCollection } from "@/api/collections";
import { ApiError, errorText } from "@/api/client";
import {
  creatorName,
  itemTypeLabel,
  labelFor,
  type Creator,
  type ItemType,
} from "@/api/itemFields";
import { createItem, updateItem, type Item, type ItemFields } from "@/api/items";
import { listTags, resolveTagNames, setItemTags, tagNames, type Tag } from "@/api/tags";
import { noteHtmlToText } from "@/lib/noteHtml";
import type {
  Change,
  ItemFormInitial,
  ItemFormSubmission,
} from "@/components/library/ItemForm";

/** An item as it was when its form was opened. The save goes here, not
 *  to whatever is selected by the time it is pressed. */
export interface EditTarget {
  item: Item;
  /** The space the item lives in: its tags and collections are that
   *  space's, whichever one is being browsed. */
  slug: string;
  initial: ItemFormInitial;
  /** What the next save's changes are measured against. */
  base: ItemFields;
}

interface Conflict {
  fields: string[];
  current: ItemFields;
}

function conflictOf(error: unknown): Conflict | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const body = error.body as Partial<Conflict> | null;
  return body?.fields && body.current ? (body as Conflict) : null;
}

/**
 * The base for saving again after a refusal, which then replaces the
 * values the user has been told about.
 *
 * Only the refused fields move to what the server has. The form doesn't
 * hold the others' new values, so with those in the base as well its old
 * ones would count as changes, and undo what somebody else saved.
 */
export function baseAfter(error: unknown, base: ItemFields): ItemFields {
  const conflict = conflictOf(error);
  if (!conflict) return base;
  const next = { ...base, data: { ...base.data } };
  for (const field of conflict.fields) {
    if (field === "item_type") next.item_type = conflict.current.item_type;
    else if (field in conflict.current.data)
      next.data[field] = conflict.current.data[field];
    else delete next.data[field];
  }
  return next;
}

/** Enough to recognise a value by, without pushing the form away. */
const SHOWN_VALUE_LENGTH = 100;

function describeField(field: string, current: ItemFields): string {
  if (field === "item_type") {
    return `Item Type is now “${itemTypeLabel(current.item_type)}”.`;
  }
  // Not one of the plain fields, so without a label among theirs.
  const creators = field === "creators";
  const label = creators ? "The list of creators" : labelFor(field);
  const value = current.data[field];
  let text: string;
  if (value == null) text = "";
  else if (creators && Array.isArray(value)) {
    text = (value as Creator[]).map(creatorName).filter(Boolean).join(", ");
  } else if (typeof value === "object") return `${label} has been changed.`;
  else if (field === "note" && current.item_type === "note")
    text = noteHtmlToText(String(value));
  else text = String(value);
  text = text.replace(/\s+/g, " ").trim();
  if (!text) return `${label} is now empty.`;
  if (text.length > SHOWN_VALUE_LENGTH) {
    text = `${text.slice(0, SHOWN_VALUE_LENGTH).trimEnd()}…`;
  }
  return `${label} is now “${text}”.`;
}

/** Why a save failed, one line per value that is in its way. */
export function saveErrorText(error: unknown): string {
  const conflict = conflictOf(error);
  if (!conflict) return errorText(error);
  return [
    "this was also changed somewhere else after you opened the form.",
    ...conflict.fields.map((field) => describeField(field, conflict.current)),
    "Your entries are still here. Save again to replace the above with them.",
  ].join("\n");
}

/** `tags` are those of the item's own space, undefined when the list
 *  isn't there. */
export function editTarget(
  item: Item,
  slug: string,
  tags: Tag[] | undefined,
): EditTarget {
  const names = tagNames(item.tag_ids, tags);
  return {
    item,
    slug,
    initial: {
      item_type: item.item_type as ItemType,
      data: item.data,
      collection_ids: item.collection_ids,
      tag_names: names,
      unnamed_tags: item.tag_ids.length - names.length,
    },
    base: { item_type: item.item_type, data: item.data },
  };
}

/** `current` with the change applied, or null when that leaves it as it is. */
function applied(current: string[], change: Change): string[] | null {
  const next = new Set(current);
  for (const id of change.removed) next.delete(id);
  for (const id of change.added) next.add(id);
  const same = next.size === current.length && current.every((id) => next.has(id));
  return same ? null : [...next];
}

/**
 * Create the item, or update `item` when given.
 *
 * Only the user's own changes are written. Collections are added and
 * removed one by one; tags are replaced as a whole by the API, so there
 * the changes are applied to what the server says the item has now. A
 * tag the form couldn't show is therefore never removed.
 *
 * Tag names are resolved first: when that fails, nothing was written.
 * `base` is what the edit of an existing item started from; see
 * `ItemUpdate`. `onWritten` runs once the item itself is, with the base for
 * saving again, so that a caller can retry a later failure without
 * creating the item again.
 */
export async function saveItem({
  slug,
  item,
  base,
  form,
  onWritten,
}: {
  slug: string;
  item: Item | null;
  base?: ItemFields;
  form: ItemFormSubmission;
  onWritten?: (item: Item, base: ItemFields) => void;
}): Promise<{ item: Item; createdTags: Tag[] }> {
  const tagChange: Change = { added: [], removed: [] };
  let createdTags: Tag[] = [];
  if (form.tags.added.length > 0 || form.tags.removed.length > 0) {
    const known = await listTags(slug);
    const removed = new Set(form.tags.removed.map((n) => n.toLowerCase()));
    tagChange.removed = known
      .filter((t) => removed.has(t.name.toLowerCase()))
      .map((t) => t.id);
    const resolved = await resolveTagNames(slug, form.tags.added, known);
    tagChange.added = resolved.ids;
    createdTags = resolved.created;
  }

  const fields = { item_type: form.item_type, data: form.data };
  const saved = item
    ? await updateItem(item.id, { ...fields, base })
    : await createItem(slug, fields);
  // What was sent rather than `saved`, which can hold others' changes that
  // the form doesn't show.
  onWritten?.(saved, fields);

  const filedIn = new Set(saved.collection_ids);
  for (const id of form.collections.added) {
    if (!filedIn.has(id)) await addItemToCollection(saved.id, id);
  }
  for (const id of form.collections.removed) {
    if (filedIn.has(id)) await removeItemFromCollection(saved.id, id);
  }
  const tagIds = applied(saved.tag_ids, tagChange);
  if (tagIds) await setItemTags(saved.id, tagIds);
  return { item: saved, createdTags };
}
