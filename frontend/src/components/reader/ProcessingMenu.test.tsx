import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ProcessingMenu from "./ProcessingMenu";
import { mockApi, refuse, renderWithProviders, type ApiCall } from "@/test/utils";

const ROW = {
  attachment_id: "att-1",
  needs_ocr: true,
  needs_outline: false,
  ocr_status: "cancelled",
  ocr_engine: null,
  outline_status: "cancelled",
  outline_engine: null,
  can_restore_original: true,
};
const RESTORE = "/api/attachments/att-1/processing/restore_original";

let confirm: ReturnType<typeof vi.spyOn>;
let reload: ReturnType<typeof vi.fn>;

beforeEach(() => {
  confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
  reload = vi.fn();
  vi.stubGlobal("location", { reload });
});

async function openMenu(
  row: object = {},
  answer: unknown = { attachment_id: "att-1", restored: true },
): Promise<{ writes: ApiCall[]; button: HTMLElement }> {
  const writes = mockApi({
    "GET /api": { name: "shelf", version: "1", image_tag: "test" },
    "GET /api/attachments/att-1/processing": { ...ROW, ...row },
    [`POST ${RESTORE}`]: () => answer,
  });
  renderWithProviders(<ProcessingMenu attachmentId="att-1" />);
  await userEvent.click(screen.getByRole("button", { name: "Processing" }));
  // The row has loaded once its status shows.
  await screen.findAllByText(/cancelled/);
  return {
    writes,
    button: screen.getByRole("button", { name: "Restore original" }),
  };
}

describe("Restore original", () => {
  it("is disabled when there is nothing to undo", async () => {
    const { button } = await openMenu({ can_restore_original: false });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("title", "Already shown as uploaded");
  });

  it("says what happens, then restores and reloads", async () => {
    const { button, writes } = await openMenu();
    expect(button).toBeEnabled();
    await userEvent.click(button);
    const question = confirm.mock.calls[0][0] as string;
    expect(question).toMatch(/OCR copy and the generated table of contents/);
    expect(question).toMatch(/removed for everyone/);
    expect(question).toMatch(/can't be searched until OCR is run again/);
    expect(question).toMatch(/Highlights and notes stay/);
    await waitFor(() => expect(reload).toHaveBeenCalled());
    expect(writes.map((w) => w.path)).toEqual([RESTORE]);
  });

  it("does nothing when the question is declined", async () => {
    confirm.mockReturnValue(false);
    const { button, writes } = await openMenu();
    await userEvent.click(button);
    expect(writes).toEqual([]);
  });

  it("reports a failure and doesn't reload", async () => {
    const alert = vi.spyOn(window, "alert").mockImplementation(() => {});
    const { button } = await openMenu({}, refuse("Storage is down", 503));
    await userEvent.click(button);
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith(
        "Could not restore the original: Storage is down",
      ),
    );
    expect(reload).not.toHaveBeenCalled();
  });

  it("offers OCR and the outline for a restored file", async () => {
    await openMenu();
    for (const name of [/Re-OCR \(Tesseract/, "Regenerate outline"]) {
      expect(screen.getByRole("button", { name })).toBeEnabled();
    }
  });
});
