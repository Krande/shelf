import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { uploadAttachment, UploadUnconfirmedError } from "./attachments";

const ROW = {
  id: "att-1",
  item_id: "item-1",
  filename: "a.pdf",
  content_type: "application/pdf",
  size_bytes: 3,
  uploaded_at: null,
};
const FILE = new File(["abc"], "a.pdf", { type: "application/pdf" });

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

/** Register and PUT succeed; /complete gives `answers` in turn, the last
 *  one from then on. Returns the methods and paths requested. */
function stubUpload(answers: (() => Response)[]): string[] {
  const seen: string[] = [];
  let n = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      seen.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/complete")) {
        return answers[Math.min(n++, answers.length - 1)]();
      }
      if (url === "https://store/put") return new Response(null);
      return json({ attachment: ROW, upload_url: "https://store/put" }, 201);
    }),
  );
  return seen;
}

const completes = (seen: string[]) =>
  seen.filter((s) => s.endsWith("/complete")).length;
const down = () => json({}, 503);
const dropped = () => {
  throw new TypeError("Failed to fetch");
};

describe("uploadAttachment: confirming the upload", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("tries again after a 5xx and after a dropped connection", async () => {
    const done = { ...ROW, uploaded_at: "2026-01-01T00:00:00Z" };
    const seen = stubUpload([down, dropped, () => json(done)]);
    const result = uploadAttachment("item-1", FILE);
    await vi.runAllTimersAsync();
    expect(await result).toEqual(done);
    expect(completes(seen)).toBe(3);
  });

  it.each([
    ["503", down],
    ["Failed to fetch", dropped],
  ])("says the file arrived when it keeps failing (%s)", async (why, answer) => {
    const seen = stubUpload([answer]);
    const failure = uploadAttachment("item-1", FILE).catch((e: Error) => e);
    await vi.runAllTimersAsync();
    const error = (await failure) as Error;
    expect(error).toBeInstanceOf(UploadUnconfirmedError);
    const { message } = error;
    expect(message).toMatch(/file arrived, but the upload couldn't be confirmed/);
    expect(message).toContain(why);
    expect(completes(seen)).toBe(4);
    // The row stays, so the clean-up can still finish it.
    expect(seen.some((s) => s.startsWith("DELETE"))).toBe(false);
  });

  it("doesn't retry a 4xx, nor call a missing file arrived", async () => {
    const seen = stubUpload([() => json({}, 409)]);
    const failure = uploadAttachment("item-1", FILE).catch((e: Error) => e);
    await vi.runAllTimersAsync();
    const error = (await failure) as Error;
    expect(error).not.toBeInstanceOf(UploadUnconfirmedError);
    expect(error.message).toBe("Upload failed: the file is not in storage");
    expect(completes(seen)).toBe(1);
  });
});
