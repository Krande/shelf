import { describe, expect, it } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import StorageCleanupSection from "./StorageCleanupSection";
import { mockFetch, renderWithProviders } from "@/test/utils";

const SWEEP = "/api/me/attachments/cleanup-orphans";

describe("StorageCleanupSection", () => {
  it.each([
    [{ finished: 2, deleted: 1 }, "Finished 2 uploads. Deleted 1 pending attachment."],
    [{ finished: 1, deleted: 0 }, "Finished 1 upload."],
    [{ finished: 0, deleted: 0 }, "No pending uploads were cleaned up."],
  ])("reports what the clean-up did: %o", async (body, text) => {
    mockFetch({ [SWEEP]: { body } });
    renderWithProviders(<StorageCleanupSection />);
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("shows a failed clean-up", async () => {
    mockFetch({ [SWEEP]: { status: 500 } });
    renderWithProviders(<StorageCleanupSection />);
    fireEvent.click(screen.getByRole("button"));
    expect(await screen.findByText(/Cleanup failed/)).toBeInTheDocument();
  });
});
