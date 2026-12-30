import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import ProcessingSection from "./ProcessingSection";
import type { ProcessingAttachment, ProcessingStats } from "@/api/processing";
import { mockApi, refuse, renderWithProviders } from "@/test/utils";

const STATS = "GET /api/me/processing/stats";
const LIST = "GET /api/me/processing/attachments";
const RESCAN = "POST /api/me/extraction/attachments/a1/rescan";

function stats(over: Partial<ProcessingStats> = {}): ProcessingStats {
  return {
    needs_ocr: 0,
    needs_outline: 0,
    ocr_untouched: 0,
    ocr_queued: 0,
    ocr_running: 0,
    ocr_done: 0,
    ocr_failed: 0,
    outline_untouched: 0,
    outline_queued: 0,
    outline_running: 0,
    outline_done: 0,
    outline_failed: 0,
    convert_queued: 0,
    convert_running: 0,
    convert_failed: 0,
    assessed: 0,
    not_assessed: 0,
    total_pdfs: 0,
    ...over,
  };
}

function row(over: Partial<ProcessingAttachment> = {}): ProcessingAttachment {
  return {
    id: "a1",
    item_id: "i1",
    item_title: "Example",
    filename: "example.docx",
    page_count: null,
    text_chars: null,
    chars_per_page: null,
    alpha_ratio: null,
    replacement_char_ratio: null,
    toc_entry_count: null,
    needs_ocr: false,
    needs_outline: false,
    ocr_status: "untouched",
    ocr_engine: null,
    ocr_completed_at: null,
    outline_status: "untouched",
    outline_engine: null,
    outline_completed_at: null,
    convert_status: "untouched",
    convert_error: null,
    has_pdf: true,
    assessed_at: null,
    progress_done: null,
    progress_total: null,
    ...over,
  };
}

async function openBucket(name: RegExp): Promise<HTMLElement> {
  fireEvent.click(await screen.findByRole("button", { name }));
  return screen.findByRole("table");
}

const actions = (table: HTMLElement) =>
  within(table)
    .queryAllByRole("button")
    .map((b) => b.textContent?.trim());

describe("ProcessingSection", () => {
  it("shows why a conversion failed and tries it again", async () => {
    const writes = mockApi({
      [STATS]: stats({ convert_failed: 1, total_pdfs: 1 }),
      [LIST]: [
        row({ convert_status: "failed", convert_error: "made-up reason", has_pdf: false }),
      ],
      [RESCAN]: { selected: 1, enqueued: 1 },
    });
    renderWithProviders(<ProcessingSection />);
    const table = await openBucket(/Conversion failed/);

    expect(within(table).getByText(/made-up reason/)).toBeInTheDocument();
    expect(actions(table)).toEqual(["Convert again"]);

    fireEvent.click(within(table).getByRole("button", { name: "Convert again" }));
    await waitFor(() =>
      expect(writes.map((w) => `${w.method} ${w.path}`)).toEqual([RESCAN]),
    );
  });

  it("says so when trying again is refused", async () => {
    mockApi({
      [STATS]: stats({ convert_failed: 1 }),
      [LIST]: [row({ convert_status: "failed", has_pdf: false })],
      [RESCAN]: () => refuse("not allowed"),
    });
    renderWithProviders(<ProcessingSection />);
    const table = await openBucket(/Conversion failed/);
    fireEvent.click(within(table).getByRole("button", { name: "Convert again" }));
    expect(await screen.findByText(/Failed to convert again/)).toBeInTheDocument();
  });

  it.each([
    ["queued", { convert_status: "queued", has_pdf: false }, []],
    ["running", { convert_status: "running", has_pdf: false }, []],
    ["never converted", { has_pdf: false }, ["Convert"]],
    ["converted", { convert_status: "done" }, ["OCR", "Outline"]],
    ["a PDF", {}, ["OCR", "Outline"]],
    [
      "failed, with an earlier rendering",
      { convert_status: "failed" },
      ["Convert again", "OCR", "Outline"],
    ],
  ] as [string, Partial<ProcessingAttachment>, string[]][])(
    "offers what a file can take: %s",
    async (_name, over, expected) => {
      mockApi({ [STATS]: stats({ not_assessed: 1 }), [LIST]: [row(over)] });
      renderWithProviders(<ProcessingSection />);
      expect(actions(await openBucket(/Not assessed/))).toEqual(expected);
    },
  );

  it("asks for the files of the conversion group that is opened", async () => {
    mockApi({
      [STATS]: stats({ convert_queued: 2, convert_running: 1 }),
      [LIST]: [row({ convert_status: "queued", has_pdf: false })],
    });
    renderWithProviders(<ProcessingSection />);
    const table = await openBucket(/Conversion queued/);
    expect(within(table).getByText("Conversion queued")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Conversion running/ })).toBeEnabled();
    expect(screen.getByRole("button", { name: /Conversion failed/ })).toBeDisabled();
    const urls = vi.mocked(fetch).mock.calls.map(([url]) => String(url));
    expect(urls.some((u) => u.includes("bucket=convert_queued"))).toBe(true);
  });
});
