import { expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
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
