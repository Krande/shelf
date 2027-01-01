import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, createEvent, fireEvent, screen, waitFor } from "@testing-library/react";
import LibraryPage from "./LibraryPage";
import ProtectedRoute from "@/components/ProtectedRoute";
import { resetSessionExpiryForTests } from "@/auth/expiry";
import { makeMe, renderWithProviders } from "@/test/utils";

const SPACE = {
  id: "sp-1",
  slug: "s1",
  name: "Space one",
  is_personal: true,
  role: "owner",
  is_owner: true,
  is_inherited: false,
};
const STORE = "https://store/put";
const COLLECTION = {
  id: "c-reports",
  space_id: SPACE.id,
  parent_id: null as string | null,
  name: "Reports",
  description: null,
  position: 0,
  is_inherited: false,
};
const COLLECTIONS = [
  COLLECTION,
  { ...COLLECTION, id: "c-drafts", name: "Drafts", parent_id: "c-reports" },
  {
    ...COLLECTION,
    id: "c-borrowed",
    name: "Borrowed",
    space_id: "sp-2",
    space_name: "Other space",
    is_inherited: true,
  },
];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

/**
 * A server holding one space. Uploads go as far as `put` and `complete`
 * let them; created and deleted items show in the listing.
 */
function stubServer(
  answer: { put: number; complete: number },
  space: object = SPACE,
) {
  const filed: { item: string; collection: string }[] = [];
  const items: { id: string; data: { title: string } }[] = [];
  const deleted: string[] = [];
  let completes = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? "GET";
      const path = url.split("?")[0];
      if (url === STORE) return json({}, answer.put);
      if (path === "/api/me") return json(makeMe());
      if (path === "/api/me/spaces") return json([space]);
      if (path === "/api/spaces/s1/items" && method === "POST") {
        const item = {
          ...JSON.parse(init!.body as string),
          id: `item-${items.length + 1}`,
          space_id: SPACE.id,
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
          deleted_at: null,
          collection_ids: [],
          tag_ids: [],
        };
        items.push(item);
        return json(item, 201);
      }
      if (path === "/api/spaces/s1/items") {
        return json({ items: [...items], total: items.length });
      }
      if (path.startsWith("/api/items/") && method === "DELETE") {
        const id = path.split("/")[3];
        deleted.push(id);
        items.splice(items.findIndex((i) => i.id === id), 1);
        return new Response(null, { status: 204 });
      }
      if (/^\/api\/items\/[^/]+\/attachments$/.test(path) && method === "POST") {
        return json({ attachment: { id: "att-1" }, upload_url: STORE }, 201);
      }
      if (path === "/api/attachments/att-1/complete") {
        completes += 1;
        return json({ id: "att-1" }, answer.complete);
      }
      if (path === "/api/attachments/att-1") {
        return new Response(null, { status: 204 });
      }
      if (path === "/api/spaces/s1/collections") return json(COLLECTIONS);
      const filing = path.match(/^\/api\/items\/([^/]+)\/collections/);
      if (filing && method !== "GET") {
        const sent = `${path} ${init?.body ?? ""}`;
        const c = COLLECTIONS.find((x) => sent.includes(x.id));
        filed.push({ item: filing[1], collection: c?.name ?? sent });
        return json({});
      }
      if (path.endsWith("/revisions")) return json({}, 404);
      // The rest of the page: collections, tags, pins, …
      return json([]);
    }),
  );
  return { deleted, filed, items, completes: () => completes };
}

async function uploadFile() {
  const { container } = renderWithProviders(
    <ProtectedRoute>
      <LibraryPage />
    </ProtectedRoute>,
  );
  const button = await screen.findByRole("button", { name: "Upload" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.change(container.querySelector("input[type=file][multiple]")!, {
    target: { files: [new File(["abc"], "drawing.pdf", { type: "application/pdf" })] },
  });
}

describe("LibraryPage: a new document whose upload fails", () => {
  const alert = vi.fn();

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    resetSessionExpiryForTests();
    alert.mockClear();
    vi.stubGlobal("alert", alert);
    // Not in jsdom; the page asks for the screen's width.
    vi.stubGlobal("matchMedia", () => ({
      matches: true,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    [503, 4],
    [403, 1],
    [404, 1],
  ])(
    "keeps the document when the file arrived but /complete gives %i",
    async (complete, tries) => {
      const server = stubServer({ put: 200, complete });
      await uploadFile();
      await waitFor(() => expect(server.completes()).toBe(1));
      // Past the pauses between tries.
      await act(() => vi.advanceTimersByTimeAsync(10_000));

      await waitFor(() => expect(alert).toHaveBeenCalledTimes(1));
      expect(alert.mock.calls[0][0]).toMatch(
        /drawing\.pdf: The file arrived, but the upload couldn't be confirmed/,
      );
      expect(server.completes()).toBe(tries);
      expect(server.deleted).toEqual([]);
      expect((await screen.findAllByText("drawing")).length).toBeGreaterThan(0);
    },
  );

  it.each([
    ["storage has no such file", { put: 200, complete: 409 }],
    ["the file never got there", { put: 500, complete: 200 }],
  ])("removes the document when %s", async (_why, answer) => {
    const server = stubServer(answer);
    await uploadFile();
    await waitFor(() => expect(alert).toHaveBeenCalledTimes(1));
    expect(alert.mock.calls[0][0]).toMatch(/drawing\.pdf: Upload failed/);
    expect(server.deleted).toEqual(["item-1"]);
    expect(screen.queryByText("drawing")).toBeNull();
  });
});

const PDF = new File(["abc"], "drawing.pdf", { type: "application/pdf" });

/** A drag event as the browser sends it for files from outside the page. */
function drag(
  kind: "dragEnter" | "dragOver" | "dragLeave" | "drop",
  target: Element,
  files: File[] = [PDF],
  types: string[] = ["Files"],
) {
  const event = createEvent[kind](target, {
    dataTransfer: { types, files, getData: () => "", dropEffect: "copy" },
  });
  fireEvent(target, event);
  return event;
}

function openLibrary() {
  return renderWithProviders(
    <ProtectedRoute>
      <LibraryPage />
    </ProtectedRoute>,
  );
}

const row = (name: string) =>
  screen.getByText(name).closest<HTMLElement>("[draggable]")!;
const isMarked = (el: Element) =>
  (el as HTMLElement).style.outline.includes("dashed");

describe("LibraryPage: files dropped from outside", () => {
  const alert = vi.fn();

  beforeEach(() => {
    resetSessionExpiryForTests();
    alert.mockClear();
    vi.stubGlobal("alert", alert);
    vi.stubGlobal("matchMedia", () => ({
      matches: true,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("marks what takes them while they are held, and nothing else", async () => {
    stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    const unfiled = screen.getByRole("button", { name: "Unfiled" });
    const trash = screen.getByRole("button", { name: "Trash" });
    expect(isMarked(row("Reports"))).toBe(false);

    drag("dragEnter", document.body);
    expect(isMarked(row("Reports"))).toBe(true);
    expect(isMarked(unfiled)).toBe(true);
    expect(isMarked(trash)).toBe(false);
    expect(isMarked(row("Borrowed"))).toBe(false);
    expect(screen.getByText(/^Drop to upload/)).toBeInTheDocument();

    drag("dragLeave", document.body);
    expect(isMarked(row("Reports"))).toBe(false);
    expect(screen.queryByText(/^Drop to upload/)).toBeNull();
  });

  it("stops marking them when the drag ends without a word", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    drag("dragOver", document.body);
    await act(() => vi.advanceTimersByTimeAsync(600));
    drag("dragOver", document.body);
    await act(() => vi.advanceTimersByTimeAsync(600));
    expect(isMarked(row("Reports"))).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(600));
    expect(isMarked(row("Reports"))).toBe(false);
  });

  it("leaves Shelf's own rows and folders to their own handling", async () => {
    stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    drag("dragEnter", document.body, [], ["application/x-shelf-items"]);
    expect(isMarked(row("Reports"))).toBe(false);
  });

  it("uploads each file into the folder they are dropped on", async () => {
    const server = stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    drag("dragOver", row("Reports"));
    const second = new File(["x"], "table.xlsx");
    drag("drop", row("Reports"), [PDF, second]);

    await waitFor(() => expect(server.completes()).toBe(2));
    expect(server.items.map((i) => i.data.title)).toEqual(["drawing", "table"]);
    expect(server.filed).toEqual([
      { item: "item-1", collection: "Reports" },
      { item: "item-2", collection: "Reports" },
    ]);
    expect(alert).not.toHaveBeenCalled();
  });

  it("files nothing for a drop on Unfiled or on the list outside a folder", async () => {
    const server = stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    drag("drop", screen.getByRole("button", { name: "Unfiled" }));
    await waitFor(() => expect(server.completes()).toBe(1));
    drag("drop", screen.getByTestId("document-list"));
    await waitFor(() => expect(server.completes()).toBe(2));
    expect(server.filed).toEqual([]);
  });

  it("opens a closed folder the files are held over", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    expect(screen.queryByText("Drafts")).toBeNull();
    drag("dragEnter", row("Reports"));
    drag("dragOver", row("Reports"));
    await act(() => vi.advanceTimersByTimeAsync(700));
    expect(screen.getByText("Drafts")).toBeInTheDocument();
  });

  it("uploads what it can and names what it can't take", async () => {
    const server = stubServer({ put: 200, complete: 200 });
    openLibrary();
    await screen.findByText("Reports");
    drag("drop", row("Reports"), [new File(["x"], "tool.exe"), PDF]);
    await waitFor(() => expect(alert).toHaveBeenCalledTimes(1));
    expect(alert.mock.calls[0][0]).toMatch(/tool\.exe: not a type of file/);
    expect(server.items.map((i) => i.data.title)).toEqual(["drawing"]);
  });

  it("takes nothing, and stays on the page, where it can't write", async () => {
    const server = stubServer(
      { put: 200, complete: 200 },
      { ...SPACE, role: "viewer", is_owner: false, is_personal: false },
    );
    openLibrary();
    await screen.findByText("Reports");
    drag("dragEnter", document.body);
    expect(isMarked(row("Reports"))).toBe(false);
    expect(screen.queryByText(/^Drop to upload/)).toBeNull();
    // Prevented, or the browser would leave the page to open the file.
    expect(drag("dragOver", row("Reports")).defaultPrevented).toBe(true);
    expect(drag("drop", row("Reports")).defaultPrevented).toBe(true);
    expect(server.items).toEqual([]);
  });
});
