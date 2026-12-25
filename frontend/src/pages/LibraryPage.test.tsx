import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import LibraryPage from "./LibraryPage";
import type { Item } from "@/api/items";
import { makeMe, mockApi, refuse, renderWithProviders } from "@/test/utils";

function space(id: string, over: object = {}) {
  return {
    id,
    slug: id,
    name: `Space ${id}`,
    is_personal: false,
    role: "owner",
    is_owner: true,
    ...over,
  };
}

function item(id: string, over: Partial<Item> = {}): Item {
  return {
    id,
    space_id: "own",
    item_type: "document",
    data: { title: `Title ${id}` },
    created_at: "2026-01-01T00:00:00+00:00",
    updated_at: "2026-01-01T00:00:00+00:00",
    deleted_at: null,
    collection_ids: [],
    tag_ids: [],
    ...over,
  };
}

const tag = (id: string, space_id: string, name: string) => ({
  id,
  space_id,
  name,
  color: null,
});

/** "own" is browsed and inherits "other", which the user can edit too. */
const ITEMS = [
  item("one", { tag_ids: ["t-own"] }),
  item("two"),
  item("far", {
    space_id: "other",
    is_inherited: true,
    tag_ids: ["t-far"],
    collection_ids: ["c-far"],
  }),
];

let listings: number;

function api(over: Record<string, unknown> = {}, items = ITEMS) {
  listings = 0;
  const perItem = Object.fromEntries(
    items.flatMap((i) => [
      [`GET /api/items/${i.id}`, i],
      [`GET /api/items/${i.id}/attachments`, []],
      [`GET /api/items/${i.id}/notes`, []],
      [`GET /api/items/${i.id}/revisions`, () => refuse("none", 404)],
      [`PATCH /api/items/${i.id}`, i],
      [`PUT /api/items/${i.id}/tags`, []],
      [`PUT /api/items/${i.id}/collections`, []],
    ]),
  );
  return mockApi({
    "GET /api/me": makeMe(),
    "GET /api/me/spaces": [space("own", { is_personal: true }), space("other")],
    "GET /api/spaces/own/items": () => {
      listings += 1;
      return { items, total: items.length };
    },
    "GET /api/spaces/own/collections": [],
    "GET /api/spaces/other/collections": [
      { id: "c-far", space_id: "other", parent_id: null, name: "Far folder", position: 0 },
    ],
    "GET /api/spaces/own/tags": () => [tag("t-own", "own", "steel")],
    "GET /api/spaces/other/tags": () => [tag("t-far", "other", "weld")],
    "GET /api/spaces/own/pins": [],
    "GET /api/spaces/own/inherits": [],
    ...perItem,
    ...over,
  });
}

let alert: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: true,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.stubGlobal("CSS", { escape: (s: string) => s });
  vi.spyOn(window, "confirm").mockReturnValue(true);
  alert = vi.spyOn(window, "alert").mockImplementation(() => {});
});

const click = async (name: string) =>
  userEvent.click(await screen.findByRole("button", { name }));
const dialog = () => screen.queryByRole("dialog");

async function edit(id: string) {
  renderWithProviders(<LibraryPage />, { route: `/library?item=${id}` });
  await click("Edit");
}

async function retitle(id: string) {
  const field = within(dialog()!).getByDisplayValue(`Title ${id}`);
  await userEvent.clear(field);
  await userEvent.type(field, "New title");
}

describe("saving an item", () => {
  it("leaves the tags and collections of an item from another space alone", async () => {
    const writes = api();
    await edit("far");
    // Named from the space it lives in, not the one being browsed.
    expect(await within(dialog()!).findByText("weld")).toBeInTheDocument();
    expect(await within(dialog()!).findByLabelText("Far folder")).toBeChecked();
    await retitle("far");
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    expect(writes.map((w) => `${w.method} ${w.path}`)).toEqual([
      "PATCH /api/items/far",
    ]);
  });

  it("creates a new tag where the item lives and keeps the others", async () => {
    const writes = api({
      "POST /api/spaces/other/tags": tag("t-new", "other", "bolt"),
    });
    await edit("far");
    await within(dialog()!).findByText("weld");
    const box = within(dialog()!).getByText("weld").parentElement!;
    await userEvent.type(within(box).getByRole("textbox"), "bolt{Enter}");
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    expect(writes.at(-1)).toEqual({
      method: "PUT",
      path: "/api/items/far/tags",
      body: { tag_ids: ["t-far", "t-new"] },
    });
  });

  it("writes nothing when a tag can't be created", async () => {
    const writes = api({
      "POST /api/spaces/own/tags": () => refuse("Name refused", 400),
    });
    await edit("two");
    await userEvent.type(screen.getByPlaceholderText("Add a tag…"), "bolt{Enter}");
    await click("Save");
    expect(await within(dialog()!).findByRole("alert")).toHaveTextContent(
      'Could not create the tag "bolt": Name refused',
    );
    expect(writes.map((w) => w.method)).toEqual(["POST"]);
    expect(within(dialog()!).getByText("bolt")).toBeInTheDocument();
  });

  it("keeps the form and what was typed when it fails", async () => {
    api({ "PATCH /api/items/one": () => refuse("Title is locked") });
    await edit("one");
    await retitle("one");
    await click("Save");
    expect(await within(dialog()!).findByRole("alert")).toHaveTextContent(
      "Title is locked",
    );
    expect(within(dialog()!).getByDisplayValue("New title")).toBeInTheDocument();
  });

  it("doesn't create the item twice when a later step failed", async () => {
    let refused = 0;
    const made = item("made");
    const writes = api({
      "GET /api/items/made": made,
      "GET /api/items/made/attachments": [],
      "GET /api/items/made/notes": [],
      "GET /api/items/made/revisions": () => refuse("none", 404),
      "POST /api/spaces/own/items": made,
      "PATCH /api/items/made": made,
      "PUT /api/items/made/tags": () => (refused++ ? [] : refuse("Try later", 503)),
    });
    renderWithProviders(<LibraryPage />, { route: "/library" });
    await screen.findByText("Title one");
    await click("New item");
    await userEvent.type(screen.getByPlaceholderText("Add a tag…"), "steel{Enter}");
    await click("Save");
    expect(await within(dialog()!).findByRole("alert")).toHaveTextContent("Try later");
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    expect(writes.map((w) => `${w.method} ${w.path}`)).toEqual([
      "POST /api/spaces/own/items",
      "PUT /api/items/made/tags",
      "PATCH /api/items/made",
      "PUT /api/items/made/tags",
    ]);
  });
});

describe("a failed action on one item", () => {
  const trashed = [item("one", { deleted_at: "2026-02-01T00:00:00+00:00" })];

  it.each([
    ["/library?item=one", "Move to trash", "DELETE /api/items/one", ITEMS, "move to trash"],
    ["/library?view=trash&item=one", "Restore", "POST /api/items/one/restore", trashed, "restore"],
    [
      "/library?view=trash&item=one",
      "Delete permanently",
      "DELETE /api/items/one",
      trashed,
      "delete permanently",
    ],
  ])("%s: %s says why", async (route, button, request, items, what) => {
    api({ [request]: () => refuse("Item is in use", 409) }, items);
    renderWithProviders(<LibraryPage />, { route });
    await click(button);
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith(`Could not ${what}: Item is in use`),
    );
  });
});

describe("a bulk action", () => {
  it("counts the failures, refreshes the list and keeps those selected", async () => {
    const writes = api({
      "DELETE /api/items/one": undefined,
      "DELETE /api/items/two": () => refuse("Item is in use", 409),
      "DELETE /api/items/far": undefined,
    });
    renderWithProviders(<LibraryPage />, { route: "/library" });
    await screen.findByText("Title one");
    for (const box of screen.getAllByRole("checkbox", { name: "Select item" })) {
      await userEvent.click(box);
    }
    const before = listings;
    await click("Move to trash");
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith(
        "Could not move 1 of 3 items to trash:\n\nItem is in use",
      ),
    );
    expect(writes).toHaveLength(3);
    await waitFor(() => expect(listings).toBeGreaterThan(before));
    expect(await screen.findByText("1 selected")).toBeInTheDocument();
  });
});
