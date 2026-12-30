import { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import NotesSection from "./NotesSection";
import { renderWithProviders } from "@/test/utils";

// ProseMirror needs layout and selection APIs jsdom doesn't have.
vi.mock("./RichTextEditor", () => ({
  default: ({
    value,
    onChange,
    disabled,
  }: {
    value: string;
    onChange: (html: string) => void;
    disabled?: boolean;
  }) => (
    <textarea
      aria-label="Note text"
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

function note(id: string, itemId: string) {
  return {
    id,
    item_id: itemId,
    content_html: `<p>${id}</p>`,
    content_text: id,
    created_at: "2026-01-01T00:00:00+00:00",
    updated_at: "2026-01-01T00:00:00+00:00",
    author_id: "u",
    visibility: "space",
    is_mine: true,
  };
}

let n = 0;
let a = "";
let b = "";
/** What a write answers; tests replace it. */
let write: (url: string, init: RequestInit) => Response | Promise<Response>;
let writes: string[];

beforeEach(() => {
  // Drafts outlive the component, so each test takes documents of its own.
  n += 1;
  a = `a${n}`;
  b = `b${n}`;
  writes = [];
  write = () => Response.json({});
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      if (init.method) {
        writes.push(`${init.method} ${url}`);
        return write(url, init);
      }
      const itemId = url.split("/")[3];
      return Response.json(itemId === a ? [note("first", a)] : []);
    }),
  );
});

const refuse = () => Response.json({ detail: "Not allowed here" }, { status: 403 });

function Harness() {
  const [id, setId] = useState(a);
  return (
    <>
      <button onClick={() => setId(a)}>select A</button>
      <button onClick={() => setId(b)}>select B</button>
      <NotesSection itemId={id} />
    </>
  );
}

const click = (name: string) =>
  userEvent.click(screen.getByRole("button", { name }));
const editor = () => screen.queryByRole<HTMLTextAreaElement>("textbox");

describe("a note draft", () => {
  it("stays with the document it was begun on", async () => {
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Note");
    await userEvent.type(editor()!, "about A");

    await click("select B");
    expect(editor()).toBeNull();

    await click("select A");
    expect(editor()).toHaveValue("about A");
    await click("Save");
    await waitFor(() => expect(editor()).toBeNull());
    expect(writes).toEqual([`POST /api/items/${a}/notes`]);
  });

  it("keeps a draft per document", async () => {
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Edit note");
    await userEvent.type(editor()!, " changed");
    await click("select B");
    await click("Note");
    await userEvent.type(editor()!, "about B");
    await click("select A");
    expect(editor()).toHaveValue("<p>first</p> changed");
    await click("select B");
    expect(editor()).toHaveValue("about B");
  });

  it("is not saved twice when its document is left and reopened mid-save", async () => {
    let answer!: (r: Response) => void;
    write = () => new Promise((resolve) => (answer = resolve));
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Note");
    await userEvent.type(editor()!, "about A");
    await click("Save");
    await click("select B");
    await click("select A");
    expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
    await act(async () => answer(Response.json({})));
    await waitFor(() => expect(editor()).toBeNull());
    expect(writes).toHaveLength(1);
  });

  it("becomes a new note when the note being edited is gone", async () => {
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Edit note");
    await userEvent.type(editor()!, " changed");
    vi.mocked(fetch).mockImplementation(async (url, init) => {
      if (init?.method) writes.push(`${init.method} ${url}`);
      return Response.json([]);
    });
    await click("select B");
    await click("select A");
    await waitFor(() => expect(screen.getByText("Notes (0)")).toBeInTheDocument());
    await click("Save");
    expect(writes).toEqual([`POST /api/items/${a}/notes`]);
  });
});

describe("a failed note request", () => {
  it("is shown for a new note, and the text stays", async () => {
    write = refuse;
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Note");
    await userEvent.type(editor()!, "about A");
    await click("Save");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not allowed here");
    expect(editor()).toHaveValue("about A");
  });

  it("is shown for a changed note, also after coming back to it", async () => {
    write = refuse;
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Edit note");
    await userEvent.type(editor()!, " changed");
    await click("Save");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not allowed here");
    await click("select B");
    expect(screen.queryByRole("alert")).toBeNull();
    await click("select A");
    expect(screen.getByRole("alert")).toHaveTextContent("Not allowed here");
    expect(editor()).toHaveValue("<p>first</p> changed");
  });

  it("shows a text saved meanwhile beside one's own, and then replaces it", async () => {
    const bodies: unknown[] = [];
    write = (_url, init) => {
      bodies.push(JSON.parse(init.body as string));
      return bodies.length > 1
        ? Response.json({})
        : Response.json(
            { detail: "Changed meanwhile", content_html: "<p>theirs</p>" },
            { status: 409 },
          );
    };
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Edit note");
    await userEvent.type(editor()!, " mine");
    await click("Save");
    expect(await screen.findByText("theirs")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("also changed somewhere else");
    expect(editor()).toHaveValue("<p>first</p> mine");
    // Still there to compare with while typing on.
    await userEvent.type(editor()!, "!");
    expect(screen.getByText("theirs")).toBeInTheDocument();
    await click("Save");
    await waitFor(() => expect(editor()).toBeNull());
    expect(bodies).toEqual([
      { content_html: "<p>first</p> mine", base_html: "<p>first</p>" },
      { content_html: "<p>first</p> mine!", base_html: "<p>theirs</p>" },
    ]);
  });

  it("writes nothing when nothing was typed", async () => {
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Edit note");
    await click("Save");
    await waitFor(() => expect(editor()).toBeNull());
    expect(writes).toEqual([]);
  });

  it("is shown for a deletion", async () => {
    write = refuse;
    vi.spyOn(window, "confirm").mockReturnValue(true);
    renderWithProviders(<Harness />);
    await screen.findByText("first");
    await click("Delete note");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not allowed here");
    expect(screen.getByText("first")).toBeInTheDocument();
  });
});
