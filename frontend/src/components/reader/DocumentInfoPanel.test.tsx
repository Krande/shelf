import { describe, expect, it, vi } from "vitest";
import { QueryClientProvider } from "@tanstack/react-query";
import { render as rtlRender, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import userEvent from "@testing-library/user-event";
import { DocumentInfoPanel } from "./DocumentInfoPanel";
import type { Item } from "@/api/items";
import type { SpaceRole } from "@/api/spaces";
import {
  conflict,
  makeQueryClient,
  mockApi,
  mockFetch,
  refuse,
  renderWithProviders,
  sequence,
} from "@/test/utils";

const ITEM: Item = {
  id: "item-1",
  space_id: "space-1",
  item_type: "journalArticle",
  data: { title: "Fatigue of welded joints", publicationTitle: "J. Struct." },
  created_at: "2026-01-01T00:00:00+00:00",
  updated_at: "2026-01-01T00:00:00+00:00",
  deleted_at: null,
  collection_ids: [],
  tag_ids: ["tag-1"],
};

function stub(role: SpaceRole) {
  return mockFetch({
    "/api/attachments/att-1": {
      body: { id: "att-1", item_id: "item-1", filename: "f.pdf" },
    },
    "/api/items/item-1": { body: ITEM },
    "/api/items/item-1/attachments": { body: [] },
    "/api/items/item-1/notes": { body: [] },
    "/api/items/item-1/revisions": { status: 404, body: { detail: "none" } },
    "/api/me/spaces": {
      body: [
        {
          id: "space-1",
          slug: "project",
          name: "Project",
          is_personal: false,
          role,
          is_owner: role === "owner",
        },
      ],
    },
    "/api/spaces/project/collections": { body: [] },
    "/api/spaces/project/tags": {
      body: [{ id: "tag-1", space_id: "space-1", name: "fatigue", color: null }],
    },
  });
}

function render(onClose = vi.fn()) {
  renderWithProviders(
    <DocumentInfoPanel attachmentId="att-1" onClose={onClose} />,
  );
  return onClose;
}

describe("DocumentInfoPanel", () => {
  it("shows the details of the item the open PDF belongs to", async () => {
    stub("editor");
    render();
    expect(
      await screen.findByRole("heading", { name: "Fatigue of welded joints" }),
    ).toBeInTheDocument();
    expect(screen.getByText("J. Struct.")).toBeInTheDocument();
    // Tag ids resolved to names through the item's own space.
    expect(await screen.findByText("fatigue")).toBeInTheDocument();
  });

  it("offers editing to someone who can edit where the item lives", async () => {
    stub("editor");
    render();
    expect(await screen.findByRole("button", { name: /edit/i })).toBeInTheDocument();
  });

  it("is read-only for a viewer", async () => {
    stub("viewer");
    render();
    await screen.findByRole("heading", { name: "Fatigue of welded joints" });
    expect(screen.queryByRole("button", { name: /^edit$/i })).toBeNull();
    expect(screen.queryByRole("button", { name: "Move to trash" })).toBeNull();
  });

  it("closes from the panel's own close button", async () => {
    stub("viewer");
    const onClose = render();
    await userEvent.click(await screen.findByRole("button", { name: "Close detail" }));
    expect(onClose).toHaveBeenCalled();
  });
});

describe("editing from the reader", () => {
  const SPACE = {
    id: "space-1",
    slug: "project",
    name: "Project",
    is_personal: false,
    role: "editor",
    is_owner: false,
  };
  const TAG = { id: "tag-1", space_id: "space-1", name: "fatigue", color: null };

  function api(over: Record<string, unknown> = {}) {
    return mockApi({
      "GET /api/attachments/att-1": { id: "att-1", item_id: "item-1" },
      "GET /api/attachments/att-2": { id: "att-2", item_id: "item-1" },
      "GET /api/items/item-1": ITEM,
      "GET /api/items/item-1/attachments": [],
      "GET /api/items/item-1/notes": [],
      "GET /api/items/item-1/revisions": refuse("none", 404),
      "GET /api/me/spaces": [SPACE],
      "GET /api/spaces/project/collections": [],
      "GET /api/spaces/project/tags": () => [TAG],
      "PATCH /api/items/item-1": ITEM,
      ...over,
    });
  }

  const click = async (name: string) =>
    userEvent.click(await screen.findByRole("button", { name }));

  async function retitle() {
    const field = screen.getByDisplayValue("Fatigue of welded joints");
    await userEvent.clear(field);
    await userEvent.type(field, "New title");
  }

  it("sends only the metadata when tags and collections weren't touched", async () => {
    const writes = api();
    render();
    await screen.findByText("fatigue");
    await click("Edit");
    await retitle();
    await click("Save");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.map((w) => `${w.method} ${w.path}`)).toEqual([
      "PATCH /api/items/item-1",
    ]);
  });

  it("keeps the tags it couldn't name", async () => {
    let listed = false;
    const writes = api({
      // Not there for the form, there again by the time it is saved.
      "GET /api/spaces/project/tags": () =>
        listed ? [TAG] : refuse("Unavailable", 503),
      "POST /api/spaces/project/tags": { ...TAG, id: "tag-2", name: "weld" },
      "PUT /api/items/item-1/tags": [],
    });
    render();
    await click("Edit");
    expect(screen.getByText(/1 tag can't be shown/)).toBeInTheDocument();
    listed = true;
    await userEvent.type(screen.getByPlaceholderText("Add a tag…"), "weld{Enter}");
    await click("Save");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.at(-1)).toEqual({
      method: "PUT",
      path: "/api/items/item-1/tags",
      body: { tag_ids: ["tag-1", "tag-2"] },
    });
  });

  it("removes the tag the user removed", async () => {
    const writes = api({ "PUT /api/items/item-1/tags": [] });
    render();
    await screen.findByText("fatigue");
    await click("Edit");
    await click("Remove tag fatigue");
    await click("Save");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.at(-1)?.body).toEqual({ tag_ids: [] });
  });

  it("keeps the form and what was typed when the save fails", async () => {
    api({ "PATCH /api/items/item-1": () => refuse("Title is locked") });
    render();
    await screen.findByText("fatigue");
    await click("Edit");
    await retitle();
    await click("Save");
    expect(await screen.findByRole("alert")).toHaveTextContent("Title is locked");
    expect(screen.getByDisplayValue("New title")).toBeInTheDocument();
  });

  it("names what changed meanwhile, and replaces only that when saved again", async () => {
    const theirs = {
      title: "Their title",
      publicationTitle: "Theirs too",
      creators: [{ creatorType: "author", firstName: "Ada", lastName: "Author" }],
    };
    const writes = api({
      "PATCH /api/items/item-1": sequence(
        conflict(["item_type", "title", "creators", "volume"], {
          item_type: "report",
          data: theirs,
        }),
        ITEM,
      ),
    });
    render();
    await screen.findByText("fatigue");
    await click("Edit");
    await retitle();
    await click("Save");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("also changed somewhere else");
    expect(alert).toHaveTextContent("Item Type is now “Report”.");
    expect(alert).toHaveTextContent("Title is now “Their title”.");
    expect(alert).toHaveTextContent("The list of creators is now “Ada Author”.");
    expect(alert).toHaveTextContent("Volume is now empty.");
    expect(alert).toHaveTextContent("Save again");
    expect(screen.getByDisplayValue("New title")).toBeInTheDocument();
    await click("Save");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(writes.map((w) => (w.body as { base: unknown }).base)).toEqual([
      { item_type: ITEM.item_type, data: ITEM.data },
      // publicationTitle stays as the form knows it: with their value here,
      // the old one in the form would count as a change and undo theirs.
      {
        item_type: "report",
        data: {
          title: theirs.title,
          publicationTitle: "J. Struct.",
          creators: theirs.creators,
        },
      },
    ]);
  });

  it("keeps what was typed when another attachment is opened", async () => {
    api();
    const qc = makeQueryClient();
    const ui = (id: string) => (
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <DocumentInfoPanel attachmentId={id} onClose={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>
    );
    const { rerender } = rtlRender(ui("att-1"));
    await screen.findByText("fatigue");
    await click("Edit");
    await retitle();
    rerender(ui("att-2"));
    await screen.findByRole("heading", { name: "Fatigue of welded joints" });
    expect(screen.getByDisplayValue("New title")).toBeInTheDocument();
  });

  it("says why moving to the trash failed", async () => {
    api({ "DELETE /api/items/item-1": () => refuse("Item is in use", 409) });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const alert = vi.spyOn(window, "alert").mockImplementation(() => {});
    render();
    await click("Move to trash");
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith("Could not move to trash: Item is in use"),
    );
  });
});
