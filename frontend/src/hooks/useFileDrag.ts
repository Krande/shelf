import { useEffect, useState } from "react";

/** A drag that says nothing for this long is over: browsers repeat
 *  `dragover` several times a second, also while the pointer rests, and
 *  not every one of them tells the page about a drag that was cancelled. */
const SILENT_AFTER_MS = 1000;

/** Whether a drag carries files from outside the page, rather than one
 *  of Shelf's own rows or folders. The names aren't readable before the
 *  drop. */
export function carriesFiles(e: { dataTransfer: DataTransfer | null }): boolean {
  return Array.from(e.dataTransfer?.types ?? []).includes("Files");
}

/**
 * True while files from outside are held over the page, so the places
 * that take them can show it.
 *
 * Also keeps a drop that misses them from doing what the browser does by
 * default: leaving the page to open the file.
 */
export function useFileDrag(): boolean {
  const [dragging, setDragging] = useState(false);

  useEffect(() => {
    let silence: ReturnType<typeof setTimeout> | undefined;
    function end() {
      clearTimeout(silence);
      setDragging(false);
    }
    function heard() {
      clearTimeout(silence);
      silence = setTimeout(end, SILENT_AFTER_MS);
      setDragging(true);
    }
    function onEnter(e: DragEvent) {
      if (carriesFiles(e)) heard();
    }
    function onOver(e: DragEvent) {
      if (!carriesFiles(e)) return;
      heard();
      // A place that takes the files has already answered.
      if (e.defaultPrevented) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "none";
    }
    function onLeave(e: DragEvent) {
      // Moving between elements names the next one; leaving the window
      // names none.
      if (!e.relatedTarget) end();
    }
    function onDrop(e: DragEvent) {
      if (carriesFiles(e)) e.preventDefault();
      end();
    }
    window.addEventListener("dragenter", onEnter);
    window.addEventListener("dragover", onOver);
    window.addEventListener("dragleave", onLeave);
    // Captured: a place that takes the drop may stop it from bubbling.
    window.addEventListener("drop", onDrop, true);
    window.addEventListener("dragend", end);
    return () => {
      clearTimeout(silence);
      window.removeEventListener("dragenter", onEnter);
      window.removeEventListener("dragover", onOver);
      window.removeEventListener("dragleave", onLeave);
      window.removeEventListener("drop", onDrop, true);
      window.removeEventListener("dragend", end);
    };
  }, []);

  return dragging;
}
