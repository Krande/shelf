import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import ItemDetail from "./ItemDetail";
import type { Item } from "@/api/items";
import { mockFetch, renderWithProviders } from "@/test/utils";

const HTML = '<p>kept <strong>text</strong></p><img src="x" onerror="x()"><p onclick="x()">two</p>';

const ITEM: Item = {
  id: "item-1",
  space_id: "space-1",
  item_type: "note",
  data: { title: "A note", note: HTML },
  created_at: "2026-01-01T00:00:00+00:00",
  updated_at: "2026-01-01T00:00:00+00:00",
  deleted_at: null,
  collection_ids: [],
  tag_ids: [],
};

describe("stored note HTML", () => {
  it("is sanitised in the item's own field and in the notes list", async () => {
    mockFetch({
      "/api/items/item-1/attachments": { body: [] },
      "/api/items/item-1/revisions": { status: 404, body: { detail: "none" } },
      "/api/items/item-1/notes": {
        body: [
          {
            id: "note-1",
            item_id: "item-1",
            content_html: HTML,
            content_text: "",
            created_at: "2026-01-01T00:00:00+00:00",
            updated_at: "2026-01-01T00:00:00+00:00",
            author_id: null,
            visibility: "space",
            is_mine: false,
          },
        ],
      },
    });
    const { container } = renderWithProviders(
      <ItemDetail item={ITEM} onEdit={vi.fn()} onDelete={vi.fn()} />,
    );
    await screen.findByText("Notes (1)");
    expect(screen.getAllByText("text")).toHaveLength(2);
    expect(container.querySelector(".tiptap-rendered img")).toBeNull();
    expect(container.querySelector("[onclick]")).toBeNull();
  });
});
