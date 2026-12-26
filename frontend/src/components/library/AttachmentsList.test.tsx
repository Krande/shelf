import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import AttachmentsList from "./AttachmentsList";
import { mockFetch, renderWithProviders } from "@/test/utils";

const PDF = {
  id: "att-1",
  item_id: "item-1",
  filename: "paper.pdf",
  content_type: "application/pdf",
  size_bytes: 4700,
  uploaded_at: "2026-01-01T00:00:00+00:00",
};

describe("AttachmentsList", () => {
  it("shows view, download and delete without a hover", async () => {
    mockFetch({ "/api/items/item-1/attachments": { body: [PDF] } });
    renderWithProviders(<AttachmentsList itemId="item-1" />);
    await screen.findByText("paper.pdf");

    // Hover-revealed controls were how nobody found the reader; each
    // action has to be on screen from the start.
    for (const name of ["Open in reader", "Download", "Delete attachment"]) {
      const button = screen.getByRole("button", { name });
      expect(button.className).not.toMatch(/\binvisible\b/);
      expect(button).toHaveAttribute("title", name);
    }
  });

  it("drops delete where the document is read-only", async () => {
    mockFetch({ "/api/items/item-1/attachments": { body: [PDF] } });
    renderWithProviders(<AttachmentsList itemId="item-1" readOnly />);
    await screen.findByText("paper.pdf");

    expect(screen.getByRole("button", { name: "Open in reader" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Delete attachment" })).toBeNull();
  });

  it("opens a converted upload in the reader", async () => {
    const docx = {
      ...PDF,
      filename: "report.docx",
      content_type:
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
      pdf_status: "converted",
    };
    mockFetch({ "/api/items/item-1/attachments": { body: [docx] } });
    renderWithProviders(<AttachmentsList itemId="item-1" />);
    await screen.findByText("report.docx");

    expect(screen.getByRole("button", { name: "Open in reader" })).toBeInTheDocument();
  });

  it("says when an upload is still converting, or failed to", async () => {
    const base = { ...PDF, content_type: "application/msword" };
    mockFetch({
      "/api/items/item-1/attachments": {
        body: [
          { ...base, id: "a", filename: "a.doc", pdf_status: "converting" },
          {
            ...base,
            id: "b",
            filename: "b.doc",
            pdf_status: "failed",
            convert_error: "gotenberg 400: password-protected",
          },
        ],
      },
    });
    renderWithProviders(<AttachmentsList itemId="item-1" />);
    await screen.findByText("a.doc");

    expect(screen.getByText("(converting to PDF…)")).toBeInTheDocument();
    expect(screen.getByText("(PDF conversion failed)")).toHaveAttribute(
      "title",
      "gotenberg 400: password-protected",
    );
    // Neither has a PDF yet, so neither opens in the reader.
    expect(screen.queryByRole("button", { name: "Open in reader" })).toBeNull();
  });

  it("names each file that failed, and still uploads the others", async () => {
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (url === "https://store/put") return new Response(null);
        if (url.endsWith("/complete")) {
          seen.push(url);
          return new Response("{}", { status: url.includes("bad") ? 404 : 200 });
        }
        if (init?.method === "POST") {
          const { filename } = JSON.parse(init.body as string);
          return new Response(
            JSON.stringify({
              attachment: { ...PDF, id: filename },
              upload_url: "https://store/put",
            }),
          );
        }
        return new Response(JSON.stringify(seen.length === 2 ? [PDF] : []));
      }),
    );
    const { container } = renderWithProviders(<AttachmentsList itemId="item-1" />);
    fireEvent.change(container.querySelector("input[type=file]")!, {
      target: { files: [new File(["a"], "bad.pdf"), new File(["b"], "good.pdf")] },
    });

    expect(
      await screen.findByText(/bad\.pdf: The file arrived, but/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/good\.pdf:/)).toBeNull();
    // Listed again although one failed.
    expect(await screen.findByText("paper.pdf")).toBeInTheDocument();
  });
});
