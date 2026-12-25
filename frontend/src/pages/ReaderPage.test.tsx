import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ReaderPage from "./ReaderPage";
import { makeMe, mockApi, refuse, renderAtRoute } from "@/test/utils";

// Rendering a PDF needs a canvas and a worker; these tests are about the
// requests around it, so a page is a button that marks a passage.
vi.mock("@/api/pdfWorkerSetup", () => ({
  pdfjs: {
    getDocument: () => ({
      promise: Promise.resolve({
        numPages: 1,
        getOptionalContentConfig: async () => [],
        destroy: async () => {},
      }),
    }),
  },
}));
vi.mock("@/components/reader/ContinuousList", () => ({
  ContinuousList: ({
    onCreateHighlight,
  }: {
    onCreateHighlight: (page: number, rects: number[][], text: string) => void;
  }) => (
    <button onClick={() => onCreateHighlight(1, [[0, 0, 1, 1]], "passage")}>
      mark passage
    </button>
  ),
}));

const HIGHLIGHT = {
  id: "h-1",
  attachment_id: "att-1",
  kind: "highlight",
  page_number: 1,
  rects: [[0, 0, 1, 1]],
  color: "#ffd400",
  text: "marked",
  created_at: "2026-01-01T00:00:00+00:00",
  updated_at: "2026-01-01T00:00:00+00:00",
};

const click = async (name: string | RegExp) =>
  userEvent.click(await screen.findByRole("button", { name }));

let alert: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  alert = vi.spyOn(window, "alert").mockImplementation(() => {});
  const no = () => refuse("Highlights are locked");
  mockApi({
    "GET /api/me": makeMe(),
    "GET /api/attachments/att-1/download": { url: "https://example.com/f.pdf" },
    "GET /api/attachments/att-1/page-dims": { pages: [{ page: 1, width: 600, height: 800 }] },
    "GET /api/attachments/att-1/annotations": [HIGHLIGHT],
    "POST /api/attachments/att-1/annotations": no,
    "PATCH /api/annotations/h-1": no,
    "DELETE /api/annotations/h-1": no,
  });
  renderAtRoute("/reader/:attachmentId", <ReaderPage />, { route: "/reader/att-1" });
});

const said = (what: string) =>
  waitFor(() =>
    expect(alert).toHaveBeenCalledWith(
      `Could not ${what}: Highlights are locked`,
    ),
  );

describe("a highlight request that fails", () => {
  it("is reported when creating", async () => {
    await click("mark passage");
    await said("save the highlight");
  });

  it("is reported when recolouring and deleting", async () => {
    await click(/^Highlights/);
    await click("Change highlight color");
    await userEvent.click(screen.getAllByRole("radio", { checked: false })[0]);
    await said("change the highlight");
    await click("Delete highlight");
    await said("delete the highlight");
  });
});
