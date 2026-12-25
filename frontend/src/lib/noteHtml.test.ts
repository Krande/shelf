import { describe, expect, it } from "vitest";
import { Editor } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import { sanitizeNoteHtml } from "./noteHtml";

function dom(html: string): HTMLElement {
  const el = document.createElement("div");
  el.innerHTML = sanitizeNoteHtml(html);
  return el;
}

describe("sanitizeNoteHtml", () => {
  it("keeps everything the note editor produces", () => {
    const editor = new Editor({
      extensions: [StarterKit],
      content:
        "<h1>One</h1><h2>Two</h2><h3>Three</h3>" +
        "<p><strong>b</strong> <em>i</em> <s>s</s> <u>u</u> <code>c</code><br>next</p>" +
        "<ul><li><p>dot</p></li></ul><ol start=\"3\"><li><p>three</p></li></ol>" +
        "<blockquote><p>quote</p></blockquote><hr>" +
        '<pre><code class="language-python">x = 1</code></pre>' +
        '<p><a href="https://example.com/a">link</a></p>',
    });
    const html = editor.getHTML();
    editor.destroy();
    const before = document.createElement("div");
    before.innerHTML = html;
    // The editor adds nofollow; only the two that protect the opener matter.
    before.querySelector("a")!.setAttribute("rel", "noopener noreferrer");
    expect(html).toContain("language-python");
    expect(html).toContain('start="3"');
    expect(dom(html).isEqualNode(before)).toBe(true);
  });

  it.each([
    ["a script", "<p>ok</p><script>window.x = 1</script>"],
    ["an event attribute", '<p onclick="x()">ok</p>'],
    ["an image", '<p>ok</p><img src="x" onerror="x()">'],
    ["a style element", "<p>ok</p><style>p { display: none }</style>"],
    ["a style attribute", '<p style="position: fixed">ok</p>'],
    ["a page class", '<p class="fixed inset-0">ok</p>'],
    ["a class next to a language", '<p>ok</p><code class="language-c fixed"></code>'],
    ["a form", '<p>ok</p><form action="/x"><input name="a"><button>b</button></form>'],
    ["an iframe", '<p>ok</p><iframe src="https://example.com"></iframe>'],
    ["svg", "<p>ok</p><svg onload='x()'><a href='javascript:x()'></a></svg>"],
    ["an id or data attribute", '<p id="root" data-x="1">ok</p>'],
  ])("drops %s", (_what, html) => {
    const el = dom(html);
    expect(el.querySelector("p")!.outerHTML).toBe("<p>ok</p>");
    expect(
      el.querySelector("script,img,style,form,input,button,iframe,svg"),
    ).toBeNull();
    expect(el.innerHTML).not.toMatch(/on\w+=|fixed|javascript:|window\.x/);
  });

  it.each(["javascript:alert(1)", "JaVa\tScript:alert(1)", "data:text/html,x", "vbscript:x"])(
    "drops the target of a %s link and keeps its text",
    (href) => {
      const a = document.createElement("a");
      a.setAttribute("href", href);
      a.textContent = "text";
      const el = dom(a.outerHTML);
      expect(el.querySelector("[href]")).toBeNull();
      expect(el.textContent).toBe("text");
    },
  );

  it("cuts a link that opens a new tab off from this one", () => {
    const rel = (html: string) => dom(html).querySelector("a")!.getAttribute("rel");
    expect(rel('<a href="https://example.com" target="_blank">x</a>')).toBe(
      "noopener noreferrer",
    );
    expect(rel('<a href="/x" target="_BLANK" rel="opener">x</a>')).toBe(
      "noopener noreferrer",
    );
    // A named target opens a tab too.
    const named = dom('<a href="/x" target="other">x</a>').querySelector("a")!;
    expect(named.hasAttribute("target")).toBe(false);
  });
});
