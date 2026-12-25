import { describe, expect, it, vi } from "vitest";
import { resolveTagNames } from "./tags";

const tag = (id: string, name: string) => ({ id, name, space_id: "s", color: null });

/** Lists `before`, then `after` once a create has been refused. */
function stub(before: unknown[], after: unknown[] | null) {
  let refused = false;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.method === "POST") {
        refused = true;
        return Response.json({ detail: "Name refused" }, { status: 400 });
      }
      if (refused && after === null) throw new Error("offline");
      return Response.json(refused ? after : before);
    }),
  );
}

describe("resolveTagNames", () => {
  it("uses the tag someone else created first", async () => {
    stub([tag("1", "Steel")], [tag("1", "Steel"), tag("2", "Weld")]);
    const { ids } = await resolveTagNames("s", ["steel", "weld"]);
    expect(ids).toEqual(["1", "2"]);
  });

  it.each([[[]], [null]])("reports a tag that can't be created", async (after) => {
    stub([], after);
    await expect(resolveTagNames("s", ["weld"])).rejects.toThrow(
      'Could not create the tag "weld": Name refused',
    );
  });
});
