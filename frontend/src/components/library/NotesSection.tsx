import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { Lock, Pencil, Plus, Trash2, Users } from "lucide-react";
import { ApiError, errorText } from "@/api/client";
import {
  type Note,
  createNote,
  deleteNote,
  listNotes,
  setNoteVisibility,
  updateNote,
} from "@/api/notes";
import { setNoteDraft, useNoteDraft, type NoteDraft } from "@/lib/noteDrafts";
import { sanitizeNoteHtml } from "@/lib/noteHtml";
import RichTextEditor from "./RichTextEditor";

/**
 * Per-item notes panel. Shows the existing notes (rendered HTML)
 * with edit + delete inline; a "+ Note" button opens the editor in
 * create mode. Notes are not part of `item.data` — they live in
 * the normalised `notes` table and are loaded on demand.
 *
 * The list holds notes shared with the item's space plus the caller's
 * own private ones. A note on an inherited document starts private; the
 * author shares it deliberately, and sharing reaches everyone who can
 * read the space that owns the document — the other subscribers, not
 * just whoever can see the reader's own space.
 */
export default function NotesSection({ itemId }: { itemId: string }) {
  // Keyed, so what a request on one item reports never shows on the next.
  return <ItemNotes key={itemId} itemId={itemId} />;
}

function ItemNotes({ itemId }: { itemId: string }) {
  const qc = useQueryClient();
  const notesQuery = useQuery({
    queryKey: ["notes", itemId],
    queryFn: () => listNotes(itemId),
  });
  const notes = notesQuery.data ?? [];

  const draft = useNoteDraft(itemId);
  // null = no edit; "" = create new; "<id>" = editing existing. A draft
  // whose note has since been deleted has no row to show in, so it is
  // offered as a new note instead.
  const orphaned =
    !!draft?.noteId &&
    notesQuery.isSuccess &&
    !notesQuery.isFetching &&
    !notes.some((n) => n.id === draft.noteId);
  const editingId = draft ? (orphaned ? "" : draft.noteId) : null;

  const saveKey = ["save-note", itemId];
  const saveDraft = useMutation({
    mutationKey: saveKey,
    mutationFn: ({ noteId, html, base }: NoteDraft) =>
      noteId === ""
        ? createNote(itemId, html)
        : updateNote(noteId, html, base),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["notes", itemId] });
      setNoteDraft(itemId, null);
    },
    // Kept with the draft: the panel may be on another item by now.
    onError: (e, failed) => {
      const theirs =
        e instanceof ApiError && e.status === 409
          ? (e.body as { content_html?: string } | null)?.content_html
          : undefined;
      if (theirs === undefined) {
        setNoteDraft(itemId, { ...failed, error: errorText(e) });
        return;
      }
      setNoteDraft(itemId, {
        ...failed,
        error: "it was also changed somewhere else after you began editing.",
        // Shown from here on, so saving again means replacing it.
        theirs,
        base: theirs,
      });
      // For the text the row shows once the draft is discarded.
      qc.invalidateQueries({ queryKey: ["notes", itemId] });
    },
  });
  // Counted across panels, so leaving the item and coming back while a
  // save is running doesn't offer to save the same draft again.
  const saving = useIsMutating({ mutationKey: saveKey }) > 0;

  const remove = useMutation({
    mutationFn: (id: string) => deleteNote(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes", itemId] }),
  });

  const share = useMutation({
    mutationFn: ({ id, next }: { id: string; next: Note["visibility"] }) =>
      setNoteVisibility(id, next),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["notes", itemId] }),
  });

  function setDraft(html: string) {
    if (editingId !== null) {
      setNoteDraft(itemId, { ...draft, noteId: editingId, html, error: undefined });
    }
  }
  function startCreate() {
    setNoteDraft(itemId, { noteId: "", html: "" });
  }
  function startEdit(n: Note) {
    setNoteDraft(itemId, {
      noteId: n.id,
      html: n.content_html,
      base: n.content_html,
    });
  }
  function cancel() {
    setNoteDraft(itemId, null);
  }
  function save() {
    if (!draft || editingId === null) return;
    // Nothing to write, and it would put back what was there when the
    // editing began if the note has been changed since.
    if (editingId !== "" && draft.html === draft.base) {
      setNoteDraft(itemId, null);
      qc.invalidateQueries({ queryKey: ["notes", itemId] });
      return;
    }
    const next = { ...draft, noteId: editingId, error: undefined };
    setNoteDraft(itemId, next);
    saveDraft.mutate(next);
  }

  // What a refusal shows goes above the buttons and pushes them down, out
  // of a panel that scrolls. They are the way on, so they stay in view.
  const actions = useRef<HTMLDivElement>(null);
  const theirs = draft?.theirs;
  useEffect(() => {
    if (theirs !== undefined) actions.current?.scrollIntoView?.({ block: "nearest" });
  }, [theirs]);

  const text = draft?.html ?? "";
  const saveError = draft?.error && (
    <p className="text-xs text-red-600" role="alert">
      Could not save the note: {draft.error}
    </p>
  );

  return (
    <div className="space-y-2">
      <div className="flex items-center justify-between">
        <span
          className="text-xs uppercase tracking-wider"
          style={{ color: "var(--color-text-muted)" }}
        >
          Notes ({notes.length})
        </span>
        {editingId === null && (
          <button
            type="button"
            onClick={startCreate}
            className="flex items-center gap-1 rounded px-2 py-1 text-xs hover:opacity-80"
            style={{ color: "var(--color-accent)" }}
          >
            <Plus className="h-3.5 w-3.5" />
            Note
          </button>
        )}
      </div>

      {editingId === "" && (
        <div className="space-y-2">
          <RichTextEditor value={text} onChange={setDraft} disabled={saving} />
          {saveError}
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={cancel}
              disabled={saving}
              className="rounded border px-2 py-1 text-xs hover:opacity-80"
              style={{
                borderColor: "var(--color-border)",
                color: "var(--color-text)",
              }}
            >
              Cancel
            </button>
            <button
              type="button"
              onClick={save}
              disabled={saving || text.trim() === "" || text === "<p></p>"}
              className="rounded px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
              style={{ backgroundColor: "var(--color-accent)" }}
            >
              {saving ? "Saving…" : "Save"}
            </button>
          </div>
        </div>
      )}

      <ul className="space-y-2">
        {notes.map((n) => {
          const editing = editingId === n.id;
          return (
            <li
              key={n.id}
              className="rounded border"
              style={{
                borderColor: "var(--color-border)",
                backgroundColor: "var(--color-surface)",
              }}
            >
              {editing ? (
                <div className="space-y-2 p-2">
                  <RichTextEditor
                    value={text}
                    onChange={setDraft}
                    disabled={saving}
                  />
                  {saveError}
                  {draft?.theirs !== undefined && (
                    <div className="space-y-1 text-xs">
                      <p>
                        This is what the note says now. Save again to replace it
                        with your text, or Cancel to keep it.
                      </p>
                      <div
                        role="region"
                        aria-label="The note as it is now"
                        tabIndex={0}
                        className="tiptap-rendered max-h-40 overflow-y-auto rounded border p-2 text-sm"
                        style={{ borderColor: "var(--color-border)" }}
                        // eslint-disable-next-line react/no-danger
                        dangerouslySetInnerHTML={{
                          __html: sanitizeNoteHtml(draft.theirs),
                        }}
                      />
                    </div>
                  )}
                  <div ref={actions} className="flex justify-end gap-2">
                    <button
                      type="button"
                      onClick={cancel}
                      disabled={saving}
                      className="rounded border px-2 py-1 text-xs hover:opacity-80"
                      style={{
                        borderColor: "var(--color-border)",
                        color: "var(--color-text)",
                      }}
                    >
                      Cancel
                    </button>
                    <button
                      type="button"
                      onClick={save}
                      disabled={saving}
                      className="rounded px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
                      style={{ backgroundColor: "var(--color-accent)" }}
                    >
                      {saving ? "Saving…" : "Save"}
                    </button>
                  </div>
                </div>
              ) : (
                <div className="p-2">
                  <div className="flex items-start gap-2">
                    <div
                      className="tiptap-rendered min-w-0 flex-1 text-sm"
                      // eslint-disable-next-line react/no-danger
                      dangerouslySetInnerHTML={{
                        __html: sanitizeNoteHtml(n.content_html),
                      }}
                    />
                    {n.is_mine && (
                      <div className="flex shrink-0 items-center gap-0.5">
                        <button
                          type="button"
                          onClick={() => startEdit(n)}
                          aria-label="Edit note"
                          title="Edit note"
                          className="rounded p-1 hover:opacity-70"
                          style={{ color: "var(--color-text-muted)" }}
                        >
                          <Pencil className="h-3.5 w-3.5" />
                        </button>
                        <button
                          type="button"
                          onClick={() => {
                            if (
                              window.confirm(
                                "Delete this note? Cannot be undone.",
                              )
                            ) {
                              remove.mutate(n.id);
                            }
                          }}
                          aria-label="Delete note"
                          title="Delete note"
                          className="rounded p-1 hover:bg-red-500/10"
                          style={{ color: "var(--color-text-muted)" }}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    )}
                  </div>

                  <div className="mt-1 flex items-center gap-2 text-xs">
                    {n.visibility === "private" ? (
                      <span
                        className="inline-flex items-center gap-1"
                        style={{ color: "var(--color-text-muted)" }}
                      >
                        <Lock className="h-3 w-3" />
                        Only you
                      </span>
                    ) : (
                      <span
                        className="inline-flex items-center gap-1"
                        style={{ color: "var(--color-text-muted)" }}
                      >
                        <Users className="h-3 w-3" />
                        Shared with this space
                      </span>
                    )}
                    {n.is_mine && (
                      <button
                        type="button"
                        onClick={() =>
                          share.mutate({
                            id: n.id,
                            next:
                              n.visibility === "private" ? "space" : "private",
                          })
                        }
                        disabled={share.isPending}
                        className="rounded border px-1.5 py-0.5 text-xs hover:opacity-80 disabled:opacity-50"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        {n.visibility === "private"
                          ? "Share"
                          : "Make private"}
                      </button>
                    )}
                  </div>
                </div>
              )}
            </li>
          );
        })}
      </ul>

      {share.error && (
        <p className="px-1 text-xs text-red-600" role="alert">
          Could not change who sees that note: {errorText(share.error)}
        </p>
      )}
      {remove.error && (
        <p className="px-1 text-xs text-red-600" role="alert">
          Could not delete the note: {errorText(remove.error)}
        </p>
      )}

      {notes.length === 0 && editingId !== "" && (
        <div
          className="px-1 text-xs"
          style={{ color: "var(--color-text-muted)" }}
        >
          No notes yet.
        </div>
      )}
    </div>
  );
}

