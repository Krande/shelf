import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render as render_, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import ItemForm from "./ItemForm";
import { makeQueryClient, mockFetch, renderWithProviders } from "@/test/utils";

function render(props: Partial<Parameters<typeof ItemForm>[0]> = {}) {
  const onClose = vi.fn();
  renderWithProviders(
    <ItemForm
      open
      title="Edit Item"
      slug="my-space"
      initial={{ item_type: "document", data: { title: "Eurocode 3" } }}
      onSubmit={() => {}}
      onClose={onClose}
      {...props}
    />,
  );
  return { onClose, dialog: screen.getByRole("dialog", { name: "Edit Item" }) };
}

beforeEach(() => {
  mockFetch({ "/api/spaces/my-space/collections": { body: [] } });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the edit window", () => {
  it("scrolls its own fields, so a long form stays on screen", () => {
    const { dialog } = render();
    expect(dialog.style.maxHeight).toMatch(/^calc\(100vh/);
    const body = dialog.querySelector(".overflow-y-auto");
    expect(body).not.toBeNull();
    expect(body).toContainElement(screen.getByDisplayValue("Eurocode 3"));
  });

  it("is resizable", () => {
    const { dialog } = render();
    expect(dialog.style.resize).toBe("both");
  });

  it("moves when its title bar is dragged", () => {
    const { dialog } = render();
    const left = parseFloat(dialog.style.left);
    const top = parseFloat(dialog.style.top);
    const bar = screen.getByText("Edit Item").parentElement!;

    fireEvent.pointerDown(bar, { clientX: 100, clientY: 50, pointerId: 1 });
    fireEvent.pointerMove(bar, { clientX: 160, clientY: 90, pointerId: 1 });
    fireEvent.pointerUp(bar, { clientX: 160, clientY: 90, pointerId: 1 });

    expect(parseFloat(dialog.style.left)).toBe(left + 60);
    expect(parseFloat(dialog.style.top)).toBe(top + 40);
  });

  it("closes on an outside click when modal", async () => {
    const { onClose, dialog } = render();
    await userEvent.click(dialog.parentElement!);
    expect(onClose).toHaveBeenCalled();
  });

  it("leaves the page behind usable when modeless", async () => {
    const { onClose, dialog } = render({ modal: false });
    const layer = dialog.parentElement!;
    // No dimming backdrop, and the layer lets clicks through to the PDF.
    expect(layer.className).not.toMatch(/bg-black/);
    expect(layer.className).toMatch(/pointer-events-none/);
    expect(dialog.className).toMatch(/pointer-events-auto/);
    await userEvent.click(layer);
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("the values in the form", () => {
  const initial = (title: string) => ({
    item_type: "document" as const,
    data: { title },
  });
  function form(props: Partial<Parameters<typeof ItemForm>[0]> = {}) {
    return (
      <ItemForm
        open
        title="Edit Item"
        slug="my-space"
        itemId="item-1"
        initial={initial("Old title")}
        onSubmit={() => {}}
        onClose={() => {}}
        {...props}
      />
    );
  }
  function renderForm() {
    const qc = makeQueryClient();
    const wrap = (ui: React.ReactElement) => (
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    );
    const { rerender } = render_(wrap(form()));
    return (props: Partial<Parameters<typeof ItemForm>[0]>) =>
      rerender(wrap(form(props)));
  }
  async function retitle(from: string, to: string) {
    const field = screen.getByDisplayValue(from);
    await userEvent.clear(field);
    await userEvent.type(field, to);
  }

  it("survive the parent drawing again, saving and failing", async () => {
    const update = renderForm();
    await retitle("Old title", "New title");
    update({});
    expect(screen.getByDisplayValue("New title")).toBeInTheDocument();
    update({ loading: true });
    update({ loading: false, error: "Refused" });
    expect(screen.getByDisplayValue("New title")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Refused");
  });

  it("are taken again when the form is reopened or opened for another item", async () => {
    const update = renderForm();
    await retitle("Old title", "New title");
    update({ open: false });
    update({ initial: initial("Saved title") });
    expect(screen.getByDisplayValue("Saved title")).toBeInTheDocument();
    update({ itemId: "item-2", initial: initial("Another item") });
    expect(screen.getByDisplayValue("Another item")).toBeInTheDocument();
  });

  it("can't be thrown away while they are being saved", async () => {
    const onClose = vi.fn();
    const update = renderForm();
    update({ loading: true, onClose });
    await userEvent.click(screen.getByRole("dialog").parentElement!);
    await userEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).not.toHaveBeenCalled();
  });
});
