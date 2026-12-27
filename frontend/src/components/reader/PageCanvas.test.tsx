/**
 * Where the text, the find marks and the links go on a page stored with
 * /Rotate, or with a CropBox that doesn't start at 0,0.
 *
 * pdfjs lays the text out on the page as stored and turns the text layer
 * with CSS. jsdom has no layout, so the boxes a browser would measure are
 * given here; the text layer is the one the real pdfjs builds.
 */
import { afterAll, beforeAll, beforeEach, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import type {
  PDFDocumentLoadingTask,
  PDFDocumentProxy,
  PDFPageProxy,
} from "pdfjs-dist";
import { CanvasBudget } from "@/lib/canvasBudget";
import { PageThumbnails } from "@/lib/pageThumbnails";
import { RenderQueue } from "@/lib/renderQueue";
import { PDF_HEIGHT, PDF_URL, PDF_WIDTH, makePdf } from "@/test/makePdf";
import { PageCanvas } from "./PageCanvas";

vi.mock("@/api/pdfWorkerSetup", async () => ({
  pdfjs: await import("pdfjs-dist/legacy/build/pdf.mjs"),
}));

const SCALE = 1.5;
/** The page's corner on screen, and the box of the word found on it. */
const ORIGIN = { left: 30, top: 50 };
const WORD = { left: 130, top: 90, width: 20, height: 64 };

let tasks: PDFDocumentLoadingTask[];
let page: PDFPageProxy;
let cropped: PDFPageProxy;

beforeAll(async () => {
  const pdfjs = await import("pdfjs-dist/legacy/build/pdf.mjs");
  tasks = ["", "/CropBox [20 30 280 380]"].map((entries) =>
    pdfjs.getDocument({ data: makePdf([["alder birch"]], entries) }),
  );
  [page, cropped] = await Promise.all(
    tasks.map(async (t) => (await t.promise).getPage(1)),
  );
});

afterAll(async () => {
  await Promise.all((tasks ?? []).map((t) => t.destroy()));
});

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    canvas: document.createElement("canvas"),
    drawImage: () => {},
    measureText: () => ({ width: 60 }),
  } as unknown as null);
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
    ORIGIN as DOMRect,
  );
  // jsdom has no Range.getClientRects to spy on.
  Range.prototype.getClientRects = () => [WORD] as unknown as DOMRectList;
});

/** The page as if stored with /Rotate, its drawing left out. */
async function open(
  rotation: number,
  { pinch = 1, stored = page, scale: renderScale = SCALE } = {},
) {
  const turned = {
    getViewport: ({ scale }: { scale: number }) =>
      stored.getViewport({ scale, rotation }),
    streamTextContent: () => stored.streamTextContent(),
    getAnnotations: () => stored.getAnnotations(),
    render: () => ({ promise: Promise.resolve(), cancel: () => {} }),
    cleanup: () => {},
  };
  const { width, height } = turned.getViewport({ scale: 1 });
  const { container } = render(
    <PageCanvas
      doc={
        {
          getPage: async () => turned,
          getPageIndex: async () => 0,
        } as unknown as PDFDocumentProxy
      }
      pageNumber={1}
      renderScale={renderScale}
      native={{ width, height }}
      findQuery="birch"
      currentOccurrence={0}
      annotations={[]}
      focusedAnnotationId={null}
      debugText={false}
      queue={new RenderQueue()}
      budget={new CanvasBudget()}
      thumbnails={new PageThumbnails()}
      ocConfigRef={{ current: null }}
      layerVersion={0}
      tool={null}
      onCreateNote={() => {}}
      pageRef={{ current: 1 }}
      pinchScaleRef={{ current: pinch }}
      lastScrolledTo={{ current: null }}
      onCreateHighlight={() => {}}
      onFollowLink={() => {}}
    />,
  );
  const mark = await waitFor(() => {
    const found = container.querySelectorAll<HTMLElement>(".shelf-find-rect");
    expect(found).toHaveLength(1);
    return found[0];
  });
  const textLayer = container.querySelector<HTMLElement>(".textLayer")!;
  expect(textLayer.dataset.mainRotation).toBe(String(rotation));
  return { mark, textLayer, container };
}

it.each([0, 90, 180, 270])(
  "keeps a find mark out of the layer pdfjs turns by %i degrees",
  async (rotation) => {
    const { mark } = await open(rotation);
    // Its box is upright already; inside, it would be turned again.
    expect(mark.closest("[data-main-rotation]")).toBeNull();
    expect(mark).toHaveClass("shelf-find-current");
    expect(mark).toHaveStyle({
      left: "100px",
      top: "40px",
      width: "20px",
      height: "64px",
    });
  },
);

it("places a find mark in unpinched coordinates", async () => {
  const { mark } = await open(90, { pinch: 2 });
  expect(mark).toHaveStyle({
    left: "50px",
    top: "20px",
    width: "10px",
    height: "32px",
  });
});

it.each([90, 270])(
  "gives the text layer the stored page's size at %i degrees",
  async (rotation) => {
    const { textLayer } = await open(rotation);
    expect(textLayer).toHaveStyle({
      width: `${PDF_WIDTH * SCALE}px`,
      height: `${PDF_HEIGHT * SCALE}px`,
    });
  },
);

// Left, top, width and height at scale 1 of the page's two links.
it.each([
  { rotation: 0, crop: false, page: [40, 130, 100, 20], url: [40, 170, 100, 20] },
  { rotation: 90, crop: false, page: [250, 40, 20, 100], url: [210, 40, 20, 100] },
  { rotation: 180, crop: false, page: [160, 250, 100, 20], url: [160, 210, 100, 20] },
  { rotation: 270, crop: false, page: [130, 160, 20, 100], url: [170, 160, 20, 100] },
  { rotation: 0, crop: true, page: [20, 110, 100, 20], url: [20, 150, 100, 20] },
  { rotation: 90, crop: true, page: [220, 20, 20, 100], url: [180, 20, 20, 100] },
])(
  "puts the link boxes on their links at $rotation degrees, cropped: $crop",
  async ({ rotation, crop, page: internal, url: external }) => {
    for (const scale of [1, 1.75]) {
      const { container } = await open(rotation, {
        stored: crop ? cropped : page,
        scale,
      });
      const boxes = await waitFor(() => {
        const found = container.querySelectorAll<HTMLElement>(".shelf-link");
        expect(found).toHaveLength(2);
        return [...found];
      });
      expect(boxes[1]).toHaveAttribute("href", PDF_URL);
      expect(
        boxes.map(({ style: s }) =>
          [s.left, s.top, s.width, s.height].map(parseFloat),
        ),
      ).toEqual([internal, external].map((box) => box.map((n) => n * scale)));
    }
  },
);
