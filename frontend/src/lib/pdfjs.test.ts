/**
 * What the reader relies on in pdfjs-dist, held against the real library.
 *
 * The other tests stand in for pdfjs, so a release that renames a method
 * or changes what one returns passes them all. This opens an actual PDF
 * and reads it through the same calls the reader and its panels make.
 *
 * The legacy build, because it carries its own polyfills: the default
 * one uses features newer than the Node versions the tests run on.
 */
import { afterAll, beforeAll, expect, it } from "vitest";
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "pdfjs-dist";
import {
  PDF_ATTACHMENT,
  PDF_HEIGHT,
  PDF_LAYER,
  PDF_URL,
  PDF_WIDTH,
  makePdf,
} from "@/test/makePdf";
import { destToPage, pageLinks, type PdfDest } from "./pdfLinks";

const PAGES = [["First page", "with two lines"], ["Second page"], ["Third page"]];

let task: PDFDocumentLoadingTask;
let doc: PDFDocumentProxy;

beforeAll(async () => {
  // jsdom has no Worker, so pdfjs loads its worker's code and runs it here.
  const pdfjs = await import("pdfjs-dist/legacy/build/pdf.mjs");
  task = pdfjs.getDocument({ data: makePdf(PAGES) });
  doc = await task.promise;
});

afterAll(async () => {
  await task?.destroy();
});

it("reads the pages, their size and their text", async () => {
  expect(doc.numPages).toBe(PAGES.length);
  for (const [i, lines] of PAGES.entries()) {
    const page = await doc.getPage(i + 1);
    const { width, height } = page.getViewport({ scale: 2 });
    expect([width, height]).toEqual([PDF_WIDTH * 2, PDF_HEIGHT * 2]);
    const { items } = await page.getTextContent();
    const text = items.map((it) => ("str" in it ? it.str : ""));
    expect(text.filter(Boolean)).toEqual(lines);
    page.cleanup();
  }
});

it("reads the outline, and each entry leads to its page", async () => {
  const outline = await doc.getOutline();
  const follow = (nodes: typeof outline) =>
    Promise.all(
      nodes.map(async (n) => [n.title, await destToPage(doc, n.dest as PdfDest)]),
    );
  expect(await follow(outline)).toEqual([
    ["Section 1", 1],
    ["Section 2", 2], // through a named destination
    ["Section 3", 3],
  ]);
  expect(await follow(outline[0].items)).toEqual([["Details", 3]]);
});

it("reads the links on a page", async () => {
  expect(await pageLinks(doc, await doc.getPage(1))).toEqual([
    { box: [40, 130, 100, 20], page: 3, url: null, label: "Page 3" },
    { box: [40, 170, 100, 20], page: null, url: PDF_URL, label: PDF_URL },
  ]);
  expect(await pageLinks(doc, await doc.getPage(2))).toEqual([]);
});

const CROP = "/CropBox [20 30 280 380]";

it.each([
  // The page's entries, then the internal and the external link's box.
  ["/Rotate 0", [40, 130, 100, 20], [40, 170, 100, 20]],
  ["/Rotate 90", [250, 40, 20, 100], [210, 40, 20, 100]],
  ["/Rotate 180", [160, 250, 100, 20], [160, 210, 100, 20]],
  ["/Rotate 270", [130, 160, 20, 100], [170, 160, 20, 100]],
  [CROP, [20, 110, 100, 20], [20, 150, 100, 20]],
  [`/Rotate 90 ${CROP}`, [220, 20, 20, 100], [180, 20, 20, 100]],
  [`/Rotate 180 ${CROP}`, [140, 220, 100, 20], [140, 180, 100, 20]],
  [`/Rotate 270 ${CROP}`, [110, 140, 20, 100], [150, 140, 20, 100]],
])("places the links on a page with %s", async (entries, internal, external) => {
  const pdfjs = await import("pdfjs-dist/legacy/build/pdf.mjs");
  const task = pdfjs.getDocument({ data: makePdf([["One"], ["Two"]], entries) });
  try {
    const doc = await task.promise;
    expect(await pageLinks(doc, await doc.getPage(1))).toEqual([
      { box: internal, page: 2, url: null, label: "Page 2" },
      { box: external, page: null, url: PDF_URL, label: PDF_URL },
    ]);
  } finally {
    await task.destroy();
  }
});

it("lists the embedded files and reads one", async () => {
  const [[id, file], ...rest] = [...(await doc.getAttachments())!];
  expect(rest).toEqual([]);
  expect(file.filename).toBe(PDF_ATTACHMENT.filename);
  const content = await doc.getAttachmentContent(id);
  expect(new TextDecoder().decode(content!)).toBe(PDF_ATTACHMENT.text);
});

it("lists the layers and turns one off", async () => {
  const config = await doc.getOptionalContentConfig();
  const [[id, group], ...rest] = [...config];
  expect(rest).toEqual([]);
  expect(group).toMatchObject({ name: PDF_LAYER, visible: true });
  config.setVisibility(id, false);
  expect(config.getGroup(id)).toMatchObject({ visible: false });
});
