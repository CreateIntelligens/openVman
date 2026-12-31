import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import type { QaQuestionRow } from "../../../api/knowledge";
import QuestionSearch from "./QuestionSearch";

it("opens the only match on Enter, but not while choosing characters", () => {
  const onOpen = vi.fn();
  const row = { id: "gout", question: "如何預防痛風？", answer: "多喝水" } as unknown as QaQuestionRow;
  render(<QuestionSearch value="痛風" rows={[row]} onChange={vi.fn()} onOpen={onOpen} />);
  const input = screen.getByRole("searchbox", { name: "搜尋問題或答案" });

  fireEvent.keyDown(input, { key: "Enter", isComposing: true });
  fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
  expect(onOpen).not.toHaveBeenCalled();

  fireEvent.keyDown(input, { key: "Enter" });
  expect(onOpen).toHaveBeenCalledWith(row);
});
