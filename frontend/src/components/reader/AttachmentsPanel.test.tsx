import { expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { PDFDocumentProxy } from "pdfjs-dist";
import { AttachmentsPanel } from "./AttachmentsPanel";

const docWith = (content: Uint8Array | null) => {
  const getAttachmentContent = vi.fn(async () => content);
  const doc = {
    getAttachments: async () =>
      new Map([
        ["one", { filename: "data.txt" }],
        ["two", { filename: "data.txt" }],
      ]),
    getAttachmentContent,
  } as unknown as PDFDocumentProxy;
  return { doc, getAttachmentContent };
};

it("saves the file that was picked, though two share a name", async () => {
  const saved: Blob[] = [];
  // jsdom has neither.
  URL.createObjectURL = (b) => (saved.push(b as Blob), "blob:x");
  URL.revokeObjectURL = () => {};
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const { doc, getAttachmentContent } = docWith(new Uint8Array([1, 2, 3]));
  render(<AttachmentsPanel doc={doc} />);

  const files = await screen.findAllByRole("button", { name: "data.txt" });
  expect(files).toHaveLength(2);
  await userEvent.click(files[1]);

  await waitFor(() => expect(saved).toHaveLength(1));
  expect(getAttachmentContent).toHaveBeenCalledExactlyOnceWith("two");
  expect(saved[0].size).toBe(3);
});

it("says so when a file's content cannot be read", async () => {
  const alert = vi.spyOn(window, "alert").mockImplementation(() => {});
  render(<AttachmentsPanel doc={docWith(null).doc} />);
  await userEvent.click((await screen.findAllByRole("button"))[0]);
  await waitFor(() =>
    expect(alert).toHaveBeenCalledWith("Could not read data.txt from this PDF."),
  );
});

/** A document with one embedded file; its list arrives when `list` is called. */
const pendingDoc = (id: string, filename: string) => {
  let list!: () => void;
  const files = new Promise((resolve) => {
    list = () => resolve(new Map([[id, { filename }]]));
  });
  const getAttachmentContent = vi.fn(async () => null);
  const doc = {
    getAttachments: () => files,
    getAttachmentContent,
  } as unknown as PDFDocumentProxy;
  return { doc, list, getAttachmentContent };
};

it("offers no file of the previous document while the next one's list loads", async () => {
  vi.spyOn(window, "alert").mockImplementation(() => {});
  const first = pendingDoc("a", "first.txt");
  const second = pendingDoc("b", "second.txt");
  first.list();
  const { rerender } = render(<AttachmentsPanel doc={first.doc} />);
  const old = await screen.findByRole("button", { name: "first.txt" });

  rerender(<AttachmentsPanel doc={second.doc} />);
  // On the button as it was, so a click on a stale row counts too.
  await userEvent.click(old);
  expect(second.getAttachmentContent).not.toHaveBeenCalled();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.getByText("Loading…")).toBeInTheDocument();

  rerender(<AttachmentsPanel doc={null} />);
  expect(screen.queryByRole("button")).toBeNull();
});

it("lists the next document's files and reads from it", async () => {
  vi.spyOn(window, "alert").mockImplementation(() => {});
  const first = pendingDoc("a", "first.txt");
  const second = pendingDoc("b", "second.txt");
  first.list();
  const { rerender } = render(<AttachmentsPanel doc={first.doc} />);
  await screen.findByRole("button", { name: "first.txt" });

  rerender(<AttachmentsPanel doc={second.doc} />);
  second.list();
  await userEvent.click(
    await screen.findByRole("button", { name: "second.txt" }),
  );
  expect(screen.getAllByRole("button")).toHaveLength(1);
  expect(second.getAttachmentContent).toHaveBeenCalledExactlyOnceWith("b");
  expect(first.getAttachmentContent).not.toHaveBeenCalled();
});
