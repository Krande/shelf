/**
 * Unsaved note text, one draft per item.
 *
 * Kept outside the notes panel because the panel follows the selection:
 * a draft held there either moves on to the next item or is lost with it.
 * Lives as long as the page does. Signing in or switching account is a
 * full page load, which drops it.
 */

import { useSyncExternalStore } from "react";

export interface NoteDraft {
  /** The note being edited, or "" for a new one. */
  noteId: string;
  html: string;
  /** The saved text this edit started from; none for a new note. */
  base?: string;
  /** What the note says now, when that refused the last save. */
  theirs?: string;
  /** Why the last attempt to save it failed. */
  error?: string;
}

const drafts = new Map<string, NoteDraft>();
const listeners = new Set<() => void>();

/** Replace the item's draft; null discards it. */
export function setNoteDraft(itemId: string, draft: NoteDraft | null): void {
  if (draft) drafts.set(itemId, draft);
  else drafts.delete(itemId);
  for (const l of listeners) l();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function useNoteDraft(itemId: string): NoteDraft | null {
  return useSyncExternalStore(subscribe, () => drafts.get(itemId) ?? null);
}
