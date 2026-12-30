import { describe, expect, it } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import ExtractionSection from "./ExtractionSection";
import type { ExtractionStats } from "@/api/extraction";
import { mockApi, renderWithProviders } from "@/test/utils";

const RESCAN = "/api/me/extraction/rescan";

function setUp(over: Partial<ExtractionStats>) {
  const writes = mockApi({
    "GET /api/me/extraction/stats": {
      extracted: 0,
      empty: 0,
      failed: 0,
      pending: 0,
      skipped: 0,
      missing: 0,
      total_pdfs: 0,
      ...over,
    },
    [`POST ${RESCAN}`]: { selected: 3, enqueued: 3 },
  });
  renderWithProviders(<ExtractionSection />);
  return writes;
}

describe("ExtractionSection", () => {
  it("retries failed readings and failed conversions together", async () => {
    const writes = setUp({ failed: 2, skipped: 1 });
    fireEvent.click(await screen.findByRole("button", { name: "Retry failed (3)" }));
    await waitFor(() =>
      expect(writes).toEqual([
        { method: "POST", path: RESCAN, body: { statuses: ["failed", "skipped"] } },
      ]),
    );
    expect(await screen.findByText(/Selected 3, enqueued 3/)).toBeInTheDocument();
  });

  it("leaves the failed ones out of the default rescan", async () => {
    const writes = setUp({ failed: 2, pending: 1, missing: 1 });
    fireEvent.click(await screen.findByRole("button", { name: "Rescan needed (2)" }));
    await waitFor(() =>
      expect(writes).toEqual([{ method: "POST", path: RESCAN, body: {} }]),
    );
  });

  it("shows files without a PDF as their own group", async () => {
    setUp({ skipped: 1 });
    expect(await screen.findByRole("button", { name: /Not converted/ })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Rescan needed" })).toBeDisabled();
  });

  it("has nothing to retry when nothing failed", async () => {
    setUp({ extracted: 1 });
    expect(await screen.findByRole("button", { name: "Retry failed" })).toBeDisabled();
  });
});
