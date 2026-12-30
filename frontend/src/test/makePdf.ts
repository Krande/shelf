/**
 * A small PDF written out by hand, for tests that need a real one.
 *
 * Every page has the given lines of selectable text. Page 1 links to the
 * last page and to a URL; the outline has one entry per page, the second
 * one reached through a named destination, and "Details" nested under the
 * first. One text file is embedded and one layer is drawn on page 1.
 * `pageEntries` goes into every page's dictionary, "/Rotate 90" say.
 */
export const PDF_WIDTH = 300;
export const PDF_HEIGHT = 400;
export const PDF_ATTACHMENT = { filename: "data.txt", text: "embedded text" };
export const PDF_LAYER = "Grid";
export const PDF_URL = "https://example.com/";

export function makePdf(
  pages: string[][],
  pageEntries = "",
): Uint8Array<ArrayBuffer> {
  const objects: string[] = [];
  const add = (body: string) => objects.push(body); // the new object's number
  const stream = (data: string, dict = "") =>
    `<< ${dict} /Length ${data.length} >>\nstream\n${data}\nendstream`;
  const ref = (n: number) => `${n} 0 R`;

  // Numbers that are pointed at before the objects are written.
  const [catalog, tree, outline] = [add(""), add(""), add("")];
  const set = (n: number, body: string) => (objects[n - 1] = body);

  const font = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>");
  const layer = add(`<< /Type /OCG /Name (${PDF_LAYER}) >>`);

  const pageRefs = pages.map(() => add(""));
  const last = pageRefs[pageRefs.length - 1];
  const dest = (page: number) => `[${ref(page)} /XYZ 0 ${PDF_HEIGHT} null]`;

  pages.forEach((lines, i) => {
    const text = lines
      .map((l, n) => `BT /F1 14 Tf 40 ${340 - n * 24} Td (${l}) Tj ET`)
      .join("\n");
    const grid =
      i === 0 ? "\n/OC /L1 BDC 1 0 0 rg 40 40 220 60 re f EMC" : "";
    const content = add(stream(text + grid));
    const link = (rect: string, action: string) =>
      `<< /Type /Annot /Subtype /Link /Border [0 0 0] /Rect [${rect}] ${action} >>`;
    // The first rectangle has its corners the other way round, which a
    // PDF may do.
    const annots =
      i === 0
        ? link("140 270 40 250", `/Dest ${dest(last)}`) +
          link("40 210 140 230", `/A << /S /URI /URI (${PDF_URL}) >>`)
        : "";
    set(
      pageRefs[i],
      `<< /Type /Page /Parent ${ref(tree)} /MediaBox [0 0 ${PDF_WIDTH} ${PDF_HEIGHT}] ${pageEntries}` +
        ` /Resources << /Font << /F1 ${ref(font)} >> /Properties << /L1 ${ref(layer)} >> >>` +
        ` /Contents ${ref(content)} /Annots [${annots}] >>`,
    );
  });

  const entries = pages.map(() => add(""));
  const nested = add(
    `<< /Title (Details) /Parent ${ref(entries[0])} /Dest ${dest(last)} >>`,
  );
  entries.forEach((n, i) => {
    set(
      n,
      `<< /Title (Section ${i + 1}) /Parent ${ref(outline)}` +
        ` /Dest ${i === 1 ? "(second)" : dest(pageRefs[i])}` +
        (i > 0 ? ` /Prev ${ref(entries[i - 1])}` : "") +
        (i < entries.length - 1 ? ` /Next ${ref(entries[i + 1])}` : "") +
        (i === 0
          ? ` /First ${ref(nested)} /Last ${ref(nested)} /Count 1`
          : "") +
        " >>",
    );
  });
  set(
    outline,
    `<< /Type /Outlines /First ${ref(entries[0])}` +
      ` /Last ${ref(entries[entries.length - 1])} /Count ${pages.length + 1} >>`,
  );
  set(
    tree,
    `<< /Type /Pages /Count ${pages.length} /Kids [${pageRefs.map(ref).join(" ")}] >>`,
  );

  const file = add(stream(PDF_ATTACHMENT.text, "/Type /EmbeddedFile"));
  const name = PDF_ATTACHMENT.filename;
  const spec = add(
    `<< /Type /Filespec /F (${name}) /UF (${name}) /EF << /F ${ref(file)} >> >>`,
  );
  set(
    catalog,
    `<< /Type /Catalog /Pages ${ref(tree)} /Outlines ${ref(outline)}` +
      ` /Names << /EmbeddedFiles << /Names [(${name}) ${ref(spec)}] >>` +
      ` /Dests << /Names [(second) ${dest(pageRefs[1] ?? last)}] >> >>` +
      ` /OCProperties << /OCGs [${ref(layer)}] /D << /Order [${ref(layer)}] /ON [${ref(layer)}] >> >> >>`,
  );

  // ASCII throughout, so string offsets are byte offsets.
  let out = "%PDF-1.7\n";
  const offsets = objects.map((body, i) => {
    const at = out.length;
    out += `${i + 1} 0 obj\n${body}\nendobj\n`;
    return at;
  });
  const xref = out.length;
  out +=
    `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n` +
    offsets.map((o) => `${String(o).padStart(10, "0")} 00000 n \n`).join("") +
    `trailer\n<< /Size ${objects.length + 1} /Root ${ref(catalog)} >>\n` +
    `startxref\n${xref}\n%%EOF\n`;
  return new TextEncoder().encode(out);
}
