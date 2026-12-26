/** Opening the item form on an item, and writing back what it submits. */

import { addItemToCollection, removeItemFromCollection } from "@/api/collections";
import type { ItemType } from "@/api/itemFields";
import { createItem, updateItem, type Item } from "@/api/items";
import { listTags, resolveTagNames, setItemTags, tagNames, type Tag } from "@/api/tags";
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
 * `onWritten` runs once the item itself is, so that a caller can retry a
 * later failure without creating the item again.
 */
export async function saveItem({
  slug,
  item,
  form,
  onWritten,
}: {
  slug: string;
  item: Item | null;
  form: ItemFormSubmission;
  onWritten?: (item: Item) => void;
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
    ? await updateItem(item.id, fields)
    : await createItem(slug, fields);
  onWritten?.(saved);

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
