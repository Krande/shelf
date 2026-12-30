import { useEffect, useState } from "react";
import { Download, Paperclip } from "lucide-react";
import type { PDFDocumentProxy } from "pdfjs-dist";

interface EmbeddedFile {
  /** What pdfjs fetches the content by. Unique, unlike the filename. */
  id: string;
  filename: string;
}

/**
 * Files carried inside the PDF.
 *
 * Distinct from shelf's own attachments, which hang off the item: these
 * are embedded in the document itself, and most PDFs have none. A
 * specification that ships its worked examples as spreadsheets is the
 * usual case for one that does.
 */
export function AttachmentsPanel({ doc }: { doc: PDFDocumentProxy | null }) {
  // Kept with the document it was read from: an id means nothing in
  // another one, and `doc` changes before the next list has arrived.
  const [list, setList] = useState<{
    doc: PDFDocumentProxy;
    files: EmbeddedFile[];
  } | null>(null);

  useEffect(() => {
    if (!doc) return;
    let cancelled = false;
    doc
      .getAttachments()
      .then((found) => {
        if (cancelled) return;
        setList({
          doc,
          files: [...(found ?? [])].map(([id, { filename }]) => ({
            id,
            filename,
          })),
        });
      })
      .catch(() => {
        if (!cancelled) setList({ doc, files: [] });
      });
    return () => {
      cancelled = true;
    };
  }, [doc]);

  // The list carries names only; the bytes are read when asked for.
  async function save(from: PDFDocumentProxy, file: EmbeddedFile) {
    const content = await from.getAttachmentContent(file.id).catch(() => null);
    if (!content) {
      window.alert(`Could not read ${file.filename} from this PDF.`);
      return;
    }
    // Copied into a fresh buffer: the view pdfjs hands back can be
    // backed by memory it reuses.
    const blob = new Blob([new Uint8Array(content)]);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = file.filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  if (!list || list.doc !== doc) {
    return <Empty>Loading…</Empty>;
  }
  const { files } = list;
  if (files.length === 0) {
    return <Empty>Nothing is embedded in this PDF.</Empty>;
  }

  return (
    <div className="min-h-0 flex-1 overflow-y-auto py-1">
      <ul>
        {files.map((file) => (
          <li key={file.id}>
            <button
              type="button"
              onClick={() => void save(list.doc, file)}
              title={`Save ${file.filename}`}
              className="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs hover:opacity-80"
              style={{ color: "var(--color-text)" }}
            >
              <Paperclip className="h-3.5 w-3.5 shrink-0" />
              <span className="min-w-0 flex-1 truncate">{file.filename}</span>
              <Download
                className="h-3.5 w-3.5 shrink-0"
                style={{ color: "var(--color-text-muted)" }}
              />
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

function Empty({ children }: { children: React.ReactNode }) {
  return (
    <div
      className="px-3 py-6 text-center text-xs"
      style={{ color: "var(--color-text-muted)" }}
    >
      {children}
    </div>
  );
}
