import DOMPurify from "dompurify";

// What the note editor's StarterKit can emit, and nothing else. Notes are
// stored as the client sent them and shown to everyone who can read the
// item, so the stored HTML can't be assumed to have come from the editor.
const CONFIG = {
  ALLOWED_TAGS: [
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "b", "em", "i", "s", "del", "strike", "u", "code", "pre",
    "blockquote", "ul", "ol", "li", "a",
  ],
  // `class` is narrowed to a code block's language below; `rel` is not
  // taken from the stored HTML but set there.
  ALLOWED_ATTR: ["href", "target", "class", "start", "type"],
  ALLOW_DATA_ATTR: false,
  ALLOW_ARIA_ATTR: false,
};

// An instance of its own, so the hook applies to notes only.
const purify = DOMPurify(window);

purify.addHook("afterSanitizeAttributes", (el) => {
  // Any other class could borrow the page's own styles, such as one that
  // covers the whole window.
  if (
    el.hasAttribute("class") &&
    !(el.nodeName === "CODE" && /^language-[^\s]+$/.test(el.className))
  ) {
    el.removeAttribute("class");
  }
  if (el.hasAttribute("target")) {
    if (el.getAttribute("target")?.toLowerCase() === "_blank") {
      el.setAttribute("rel", "noopener noreferrer");
    } else {
      el.removeAttribute("target");
    }
  }
});

/** Stored note HTML, safe to hand to dangerouslySetInnerHTML. */
export function sanitizeNoteHtml(html: string): string {
  return purify.sanitize(html, CONFIG);
}

/** The text of a note, for where its formatting has no place. */
export function noteHtmlToText(html: string): string {
  const spaced = html.replace(/<\/(p|li|h[1-6]|blockquote|pre)>|<br\s*\/?>/gi, "$& ");
  return new DOMParser().parseFromString(spaced, "text/html").body.textContent ?? "";
}
