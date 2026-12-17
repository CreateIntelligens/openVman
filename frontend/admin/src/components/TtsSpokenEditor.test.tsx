import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/common";
import { fetchKnowledgeDocument, saveKnowledgeDocument, type KnowledgeDocument } from "../api/knowledge";
import TtsSpokenEditor from "./TtsSpokenEditor";

vi.mock("../api/knowledge", () => ({
  fetchKnowledgeDocument: vi.fn(),
  saveKnowledgeDocument: vi.fn(),
}));

const PATH = "TTS_SPOKEN.md";
const field = () => screen.getByLabelText<HTMLTextAreaElement>("語音讀法表內容");

beforeEach(() => { vi.resetAllMocks(); });
afterEach(cleanup);

describe("語音讀法表", () => {
  it("loads the existing document and restores unsaved changes", async () => {
    const content = "EVAK = Evak\n";
    vi.mocked(fetchKnowledgeDocument).mockResolvedValue({ content } as KnowledgeDocument);
    render(<TtsSpokenEditor projectId="p" />);
    await waitFor(() => expect(field().value).toBe(content));
    expect(fetchKnowledgeDocument).toHaveBeenCalledWith(PATH);
    fireEvent.change(field(), { target: { value: "暫存" } });
    fireEvent.click(screen.getByRole("button", { name: "還原" }));
    expect(field().value).toBe(content);
  });

  it("loads the template only when the document is missing", async () => {
    vi.mocked(fetchKnowledgeDocument).mockRejectedValue(new ApiError("找不到指定文件", 404));
    render(<TtsSpokenEditor projectId="p" />);
    await waitFor(() => expect(field().value).toContain("# 例：EVAK = Ee-vak"));
    expect(field().value.startsWith("#")).toBe(true);
    expect((screen.getByRole("button", { name: "儲存" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("saves the updated document to the current project with its loaded hash", async () => {
    vi.mocked(fetchKnowledgeDocument).mockResolvedValue({
      content: "EVAK = Evak", content_hash: "loaded-hash",
    } as KnowledgeDocument);
    vi.mocked(saveKnowledgeDocument).mockResolvedValue({
      status: "ok", document: {} as KnowledgeDocument, content_hash: "new-hash",
    });
    render(<TtsSpokenEditor projectId="p" />);
    await waitFor(() => expect(field().disabled).toBe(false));
    fireEvent.change(field(), { target: { value: "EUSR = E U S R" } });
    fireEvent.click(screen.getByRole("button", { name: "儲存" }));
    expect((await screen.findByRole("status")).textContent).toBe("已儲存，約一分鐘內生效。");
    expect(saveKnowledgeDocument).toHaveBeenCalledWith(PATH, "EUSR = E U S R", "loaded-hash", false, "p");
  });
});
