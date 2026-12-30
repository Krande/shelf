import { expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import RichTextEditor from "./RichTextEditor";

it("reports no change when it is only disabled and enabled again", async () => {
  const onChange = vi.fn();
  const editor = (disabled: boolean) => (
    <RichTextEditor value="<p>text</p>" onChange={onChange} disabled={disabled} />
  );
  const { rerender } = render(editor(false));
  await screen.findByText("text");
  rerender(editor(true));
  rerender(editor(false));
  expect(onChange).not.toHaveBeenCalled();
});

it("keeps the formatting of pasted HTML and none of its scripts", async () => {
  const onChange = vi.fn();
  render(<RichTextEditor value="" onChange={onChange} />);
  const editor = await waitFor(() => {
    const el = document.querySelector(".tiptap");
    expect(el).not.toBeNull();
    return el!;
  });
  const html =
    "<h2>Title</h2><ul><li><em>one</em></li></ul>" +
    '<p><a href="javascript:run()">two</a><img src="x" onerror="run()">' +
    "<script>run()</script></p>";
  fireEvent.paste(editor, {
    clipboardData: {
      files: [],
      items: [],
      types: ["text/html"],
      getData: (type: string) => (type === "text/html" ? html : ""),
    },
  });
  await waitFor(() => expect(onChange).toHaveBeenCalled());
  const saved: string = onChange.mock.lastCall![0];
  expect(saved).toContain("<h2>Title</h2><ul><li><p><em>one</em></p></li></ul>");
  expect(saved).toContain("two");
  expect(saved).not.toMatch(/run\(\)|script|onerror/);
});
