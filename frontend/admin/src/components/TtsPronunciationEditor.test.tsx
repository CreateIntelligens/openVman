import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/common";
import { fetchKnowledgeDocument, saveKnowledgeDocument, type KnowledgeDocument } from "../api/knowledge";
import TtsPronunciationEditor from "./TtsPronunciationEditor";

vi.mock("../api/knowledge", () => ({
  fetchKnowledgeDocument: vi.fn(),
  saveKnowledgeDocument: vi.fn(),
}));

const PATH = "TTS_PRONUNCIATION.md";
const field = () => screen.getByLabelText<HTMLTextAreaElement>("台語讀音表內容");

beforeEach(() => { vi.resetAllMocks(); });
afterEach(cleanup);

describe("台語讀音表", () => {
  it("loads the existing document and restores unsaved changes", async () => {
    const content = "醫院 = i-īnn\n";
    vi.mocked(fetchKnowledgeDocument).mockResolvedValue({ content } as KnowledgeDocument);
    render(<TtsPronunciationEditor projectId="p" />);
    await waitFor(() => expect(field().value).toBe(content));
    expect(fetchKnowledgeDocument).toHaveBeenCalledWith(PATH);
    fireEvent.change(field(), { target: { value: "暫存" } });
    fireEvent.click(screen.getByRole("button", { name: "還原" }));
    expect(field().value).toBe(content);
  });

  it("loads the template only when the document is missing", async () => {
    vi.mocked(fetchKnowledgeDocument).mockRejectedValue(new ApiError("找不到指定文件", 404));
    render(<TtsPronunciationEditor projectId="p" />);
    await waitFor(() => expect(field().value).toContain("哺乳室 = tshī-ling-sik"));
    expect(field().value.startsWith("#")).toBe(true);
    expect((screen.getByRole("button", { name: "儲存" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("saves the updated document to the current project with its loaded hash", async () => {
    vi.mocked(fetchKnowledgeDocument).mockResolvedValue({
      content: "醫院 = i-īnn", content_hash: "loaded-hash",
    } as KnowledgeDocument);
    vi.mocked(saveKnowledgeDocument).mockResolvedValue({
      status: "ok", document: {} as KnowledgeDocument, content_hash: "new-hash",
    });
    render(<TtsPronunciationEditor projectId="p" />);
    await waitFor(() => expect(field().disabled).toBe(false));
    fireEvent.change(field(), { target: { value: "哺乳室 = tshī-ling-sik" } });
    fireEvent.click(screen.getByRole("button", { name: "儲存" }));
    expect((await screen.findByRole("status")).textContent).toBe("已儲存，約一分鐘內生效。");
    expect(saveKnowledgeDocument).toHaveBeenCalledWith(PATH, "哺乳室 = tshī-ling-sik", "loaded-hash", false, "p");
  });
});
