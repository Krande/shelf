import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import { useLocation } from "react-router";
import ReaderPage from "./ReaderPage";
import { makeMe, renderAtRoute } from "@/test/utils";

const opened = vi.hoisted(() => [] as string[]);

vi.mock("@/api/pdfWorkerSetup", () => ({
  pdfjs: {
    getDocument: ({ url }: { url: string }) => {
      opened.push(url);
      return {
        promise: Promise.resolve({
          numPages: 1,
          getOptionalContentConfig: async () => [],
        }),
        destroy: async () => {},
      };
    },
  },
}));
vi.mock("@/components/reader/ContinuousList", () => ({
  ContinuousList: () => <p>pages</p>,
}));

function Address() {
  return <output>{useLocation().search}</output>;
}

/** The API of an attachment with one version, "kept", besides the upload. */
function serve({ attachment = true } = {}) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string) => {
      const url = new URL(path, "http://test");
      if (url.pathname === "/api/me") return Response.json(makeMe());
      if (url.pathname.endsWith("/download")) {
        const version = url.searchParams.get("version");
        if (!attachment || (version && version !== "kept")) {
          return Response.json({ detail: "gone" }, { status: 404, statusText: "Not Found" });
        }
        return Response.json({ url: `https://example.com/${version ?? "current"}` });
      }
      if (url.pathname.endsWith("/page-dims")) return Response.json({ pages: [{ page: 1, width: 600, height: 800 }] });
      if (url.pathname.endsWith("/annotations")) return Response.json([]);
      return Response.json({ derivations: [], current_version: "original" });
    }),
  );
}

const open = (search: string) =>
  renderAtRoute(
    "/reader/:attachmentId",
    <>
      <ReaderPage />
      <Address />
    </>,
    { route: `/reader/att-1${search}` },
  );

beforeEach(() => {
  opened.length = 0;
  vi.stubGlobal("matchMedia", () => ({
    matches: false,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});

describe("the version in the address", () => {
  it("is dropped when it was removed, and the current one opens", async () => {
    serve();
    open("?version=removed&page=3");
    await waitFor(() => expect(opened).toEqual(["https://example.com/current"]));
    expect(screen.getByRole("status")).toHaveTextContent(/^\?page=3$/);
    expect(screen.queryByText(/Failed to load PDF/)).toBeNull();
  });

  it("is opened when it exists", async () => {
    serve();
    open("?version=kept");
    await waitFor(() => expect(opened).toEqual(["https://example.com/kept"]));
    expect(screen.getByRole("status")).toHaveTextContent("?version=kept");
  });

  it("doesn't hide that the attachment itself is gone", async () => {
    serve({ attachment: false });
    open("?version=removed");
    expect(await screen.findByText(/Failed to load PDF/)).toBeInTheDocument();
    expect(opened).toEqual([]);
  });
});
