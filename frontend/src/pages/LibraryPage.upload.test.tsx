import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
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

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

/**
 * A server holding one space. Uploads go as far as `put` and `complete`
 * let them; created and deleted items show in the listing.
 */
function stubServer(answer: { put: number; complete: number }) {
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
      if (path === "/api/me/spaces") return json([SPACE]);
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
      // The rest of the page: collections, tags, pins, …
      return json([]);
    }),
  );
  return { deleted, completes: () => completes };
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
