import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { NavigationGuardProvider } from "../../../context/NavigationGuardContext";
import QuestionEditor, { type CategoryOption } from "./QuestionEditor";
import type { QuestionApi } from "./questionMutations";

const categories: CategoryOption[] = [
  { id: "zh-faq", label: "中文 › 常見問題", language: "zh" },
  { id: "en-faq", label: "English › FAQ", language: "en" },
  { id: "shared", label: "活動" },
];

const api = {
  fetchMergedQa: vi.fn(async () => []),
  saveMergedQa: vi.fn(),
  addQaEntry: vi.fn(),
  removeQaEntry: vi.fn(),
  uploadImage: vi.fn(),
} as unknown as QuestionApi;

function renderEditor(props: Partial<Parameters<typeof QuestionEditor>[0]> = {}) {
  const onSave = vi.fn(async () => {});
  render(
    <NavigationGuardProvider>
      <QuestionEditor row={null} category="" categories={categories} api={api}
        categoryClosure={() => undefined} locked={false} onClose={vi.fn()} onSave={onSave}
        onTest={vi.fn()} onDelete={vi.fn()} onOpenDocument={vi.fn()} {...props} />
    </NavigationGuardProvider>,
  );
  return { onSave, panel: within(screen.getByRole("complementary", { name: "新增題目" })) };
}

const categoryLabels = (panel: ReturnType<typeof within>) =>
  within(panel.getByLabelText("分類")).getAllByRole("option").map((option) => option.textContent);

describe("QuestionEditor 新增題目先選語言（VH-449）", () => {
  it("沒選語言時題目欄位鎖住，按儲存會被擋下並提示", () => {
    const { onSave, panel } = renderEditor();
    expect((panel.getByLabelText("語言") as HTMLSelectElement).value).toBe("");
    expect(panel.getByLabelText("問題").matches(":disabled")).toBe(true);
    expect(panel.queryByText("先選語言，才能填寫題目。")).not.toBeNull();

    fireEvent.click(panel.getByRole("button", { name: "儲存" }));
    expect(panel.getByRole("alert").textContent).toBe("請先選擇語言。");
    expect(onSave).not.toHaveBeenCalled();
  });

  it("選了語言才能填寫，分類只列該語言與不分語言的分類", () => {
    const { panel } = renderEditor();
    fireEvent.change(panel.getByLabelText("語言"), { target: { value: "en" } });

    expect(panel.getByLabelText("問題").matches(":disabled")).toBe(false);
    expect(categoryLabels(panel)).toEqual(["選擇分類", "English › FAQ", "活動"]);    // 不分語言的分類也會列出，所以不寫「只列出這個語言的分類」（VH-446）。
    expect(panel.queryByText("先選語言，才能填寫題目。")).toBeNull();
    expect(panel.queryByText(/只列出這個語言/)).toBeNull();
  });

  it("換成別的語言時，清掉不屬於新語言的分類", () => {
    const { panel } = renderEditor({ category: "zh-faq" });
    expect((panel.getByLabelText("語言") as HTMLSelectElement).value).toBe("zh");

    fireEvent.change(panel.getByLabelText("語言"), { target: { value: "en" } });
    expect((panel.getByLabelText("分類") as HTMLSelectElement).value).toBe("");
  });

  it("頁首已選語言時預先帶入", () => {
    const { panel } = renderEditor({ defaultLanguage: "en" });
    expect((panel.getByLabelText("語言") as HTMLSelectElement).value).toBe("en");
  });

  it("編輯既有題目不出現語言欄位", () => {
    render(
      <NavigationGuardProvider>
        <QuestionEditor row={{ id: "1", question: "甲", answer: "", image: "", url: "", hidden_in_file: false } as never}
          category="" categories={categories} api={api} categoryClosure={() => undefined} locked={false}
          onClose={vi.fn()} onSave={vi.fn()} onTest={vi.fn()} onDelete={vi.fn()} onOpenDocument={vi.fn()} />
      </NavigationGuardProvider>,
    );
    expect(screen.queryByLabelText("語言")).toBeNull();
  });

  it("網址欄位顯示範例 placeholder 與說明文字", () => {
    const { panel } = renderEditor({ defaultLanguage: "zh" });
    const urlInput = panel.getByLabelText("網址") as HTMLInputElement;
    expect(urlInput.getAttribute("placeholder")).toBe("https://example.com");
    expect(panel.getByText(/會在回覆下方附上「開啟相關連結」按鈕/)).toBeTruthy();
  });
});
