import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import LibraryPage from "./LibraryPage";
import type { Item } from "@/api/items";
import {
  conflict,
  makeMe,
  mockApi,
  refuse,
  renderWithProviders,
  sequence,
} from "@/test/utils";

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

  it("names what changed meanwhile, and replaces only that when saved again", async () => {
    const start = { title: "Title one", publisher: "P", place: "" };
    const writes = api(
      {
        "PATCH /api/items/one": sequence(
          conflict(["title"], {
            item_type: "document",
            data: { title: "Their title", publisher: "Q", place: "Theirs" },
          }),
          item("one"),
        ),
      },
      [item("one", { data: start })],
    );
    await edit("one");
    await retitle("one");
    await click("Save");
    const alert = await within(dialog()!).findByRole("alert");
    expect(alert).toHaveTextContent("Title is now “Their title”.");
    expect(alert).not.toHaveTextContent("Publisher");
    expect(within(dialog()!).getByDisplayValue("New title")).toBeInTheDocument();
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    // The empty field was so before: leaving it out would be a change.
    const data = { ...start, title: "New title" };
    expect(writes.map((w) => w.body)).toEqual([
      { item_type: "document", data, base: { item_type: "document", data: start } },
      {
        item_type: "document",
        data,
        base: { item_type: "document", data: { ...start, title: "Their title" } },
      },
    ]);
  });

  it("measures a save after a half-finished one against what was written", async () => {
    const writes = api({
      // Holds a change of somebody else's that the form doesn't show.
      "PATCH /api/items/two": item("two", {
        data: { title: "New title", publisher: "Theirs" },
      }),
      "PUT /api/items/two/tags": sequence(refuse("Try later", 503), []),
    });
    await edit("two");
    await retitle("two");
    await userEvent.type(screen.getByPlaceholderText("Add a tag…"), "steel{Enter}");
    await click("Save");
    expect(await within(dialog()!).findByRole("alert")).toHaveTextContent("Try later");
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    const saved = { item_type: "document", data: { title: "New title" } };
    expect(writes.filter((w) => w.method === "PATCH").at(-1)?.body).toEqual({
      ...saved,
      base: saved,
    });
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
    // Somebody may have edited it since it was created.
    expect(writes[2].body).toEqual({
      item_type: "document",
      data: {},
      base: { item_type: "document", data: {} },
    });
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

describe("filing documents in a collection", () => {
  const folder = (id: string, name: string, position: number) => ({
    id, space_id: "own", parent_id: null, name, position,
  });
  const FOLDERS = {
    "GET /api/spaces/own/collections": [
      folder("c-a", "Folder A", 0),
      folder("c-b", "Folder B", 1),
    ],
  };
  // What the page loaded. The server may know of more by now, so no
  // request may say anything about a collection the user didn't pick.
  const FILED = [
    item("one", { collection_ids: ["c-a"] }),
    item("two", { collection_ids: ["c-a", "c-b"] }),
    item("three"),
  ];
  const add = (id: string, collection: string) => ({
    method: "PUT",
    path: `/api/items/${id}/collections/${collection}`,
    body: undefined,
  });
  const remove = (id: string, collection: string) => ({
    ...add(id, collection),
    method: "DELETE",
  });
  const putB = (id: string) => `PUT /api/items/${id}/collections/c-b`;
  const ALL_TO_B = {
    [putB("one")]: undefined,
    [putB("two")]: undefined,
    [putB("three")]: undefined,
  };

  async function open(over: Record<string, unknown>, route = "/library") {
    const writes = api({ ...FOLDERS, ...over }, FILED);
    renderWithProviders(<LibraryPage />, { route });
    await screen.findByText("Folder B");
    await waitFor(() => expect(row("three")).not.toBeNull());
    return writes;
  }
  const row = (id: string) => document.querySelector(`[data-item-row="${id}"]`)!;
  const check = async (...ids: string[]) => {
    for (const id of ids) {
      await userEvent.click(
        within(row(id) as HTMLElement).getByRole("checkbox", { name: "Select item" }),
      );
    }
  };

  function drag(id: string, onto: string) {
    const data: Record<string, string> = {};
    const dataTransfer = {
      setData: (type: string, value: string) => {
        data[type] = value;
      },
      getData: (type: string) => data[type] ?? "",
    };
    fireEvent.dragStart(row(id), { dataTransfer });
    fireEvent.drop(screen.getByText(onto), { dataTransfer });
  }
  async function bulkAdd(to: string) {
    await click("Add to collection");
    await click(to);
  }

  // An entry of the detail panel's picker. The panel also shows the
  // collections the item is in as buttons, below it.
  const picker = (name: string) => screen.getAllByRole("button", { name })[0];

  // Both ways of adding several documents at once.
  const ways: [string, () => unknown][] = [
    ["dragging", () => drag("one", "Folder B")],
    ["the bulk action", () => bulkAdd("Folder B")],
  ];

  it.each(ways)("%s adds each to that collection only", async (_, act) => {
    const writes = await open(ALL_TO_B);
    await check("one", "two", "three");
    const before = listings;
    await act();
    // "two" as well: the page's word that it is there may be old.
    await waitFor(() => expect(writes).toHaveLength(3));
    expect(writes).toEqual(["one", "two", "three"].map((id) => add(id, "c-b")));
    await waitFor(() => expect(listings).toBeGreaterThan(before));
    expect(screen.getByText("3 selected")).toBeInTheDocument();
    expect(alert).not.toHaveBeenCalled();
  });

  it.each(ways)("%s says what failed and keeps it selected", async (_, act) => {
    const writes = await open({
      ...ALL_TO_B,
      [putB("one")]: () => refuse("Item not found", 404),
    });
    await check("one", "two", "three");
    const before = listings;
    await act();
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith(
        "Could not add 1 of 3 items to the collection:\n\nItem not found",
      ),
    );
    expect(writes).toHaveLength(3);
    await waitFor(() => expect(listings).toBeGreaterThan(before));
    expect(await screen.findByText("1 selected")).toBeInTheDocument();
    expect(
      within(row("one") as HTMLElement).getByRole("checkbox", { name: "Select item" }),
    ).toBeChecked();
  });

  it("leaves the selection alone when a row outside it can't be filed", async () => {
    await open({ [putB("three")]: () => refuse("Item not found", 404) });
    await check("one", "two");
    drag("three", "Folder B");
    await waitFor(() => expect(alert).toHaveBeenCalled());
    expect(screen.getByText("2 selected")).toBeInTheDocument();
  });

  it("adds and removes only the one toggled in the detail panel", async () => {
    const writes = await open(
      { [putB("one")]: undefined, "DELETE /api/items/one/collections/c-a": undefined },
      "/library?item=one",
    );
    await click("Add to collection");
    const before = listings;
    await click("Folder B");
    await waitFor(() => expect(listings).toBeGreaterThan(before));
    await userEvent.click(picker("Folder A"));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes).toEqual([add("one", "c-b"), remove("one", "c-a")]);
  });

  it("says why a toggle in the detail panel failed, and undoes it", async () => {
    const writes = await open(
      { [putB("one")]: () => refuse("Collection not found", 404) },
      "/library?item=one",
    );
    await click("Add to collection");
    const before = listings;
    await click("Folder B");
    await waitFor(() =>
      expect(alert).toHaveBeenCalledWith(
        'Could not add to "Folder B": Collection not found',
      ),
    );
    await waitFor(() => expect(listings).toBeGreaterThan(before));
    // Unticked again, so the next click adds rather than removes.
    await userEvent.click(picker("Folder B"));
    await waitFor(() => expect(writes).toHaveLength(2));
    expect(writes[1]).toEqual(add("one", "c-b"));
  });
  it("saves the collections ticked and unticked in the form, no others", async () => {
    const writes = await open(
      {
        // Filed in a third one since the page loaded.
        "PATCH /api/items/one": item("one", { collection_ids: ["c-a", "c-new"] }),
        [putB("one")]: undefined,
        "DELETE /api/items/one/collections/c-a": undefined,
      },
      "/library?item=one",
    );
    await click("Edit");
    await userEvent.click(await within(dialog()!).findByLabelText("Folder A"));
    await userEvent.click(within(dialog()!).getByLabelText("Folder B"));
    await click("Save");
    await waitFor(() => expect(dialog()).toBeNull());
    expect(writes.slice(1)).toEqual([add("one", "c-b"), remove("one", "c-a")]);
  });
});
