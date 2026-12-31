import type { ComponentProps } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import ChatInput from "./ChatInput";

function renderChatInput(overrides: Partial<ComponentProps<typeof ChatInput>> = {}) {
  const props: ComponentProps<typeof ChatInput> = {
    mode: "text",
    input: "hello",
    sending: false,
    error: "",
    slashOpen: false,
    slashMatches: [],
    clampedSlashIndex: 0,
    ttsProviders: [],
    ttsProvider: "auto",
    ttsVoice: "",
    activeTtsProvider: undefined,
    ttsFallbackToast: "",
    asrListening: false,
    asrSupported: true,
    asrSpeaking: false,
    privacyWarningsVisible: true,
    replyMode: "standard",
    onReplyModeChange: vi.fn(),
    onInputChange: vi.fn(),
    onSubmit: vi.fn(),
    onStopStreaming: vi.fn(),
    onPickSlash: vi.fn(),
    onSlashIndex: vi.fn(),
    onSlashClose: vi.fn(),
    onTtsProviderChange: vi.fn(),
    onTtsVoiceChange: vi.fn(),
    onDismissError: vi.fn(),
    onDismissFallbackToast: vi.fn(),
    onToggleAsr: vi.fn(),
    onPrivacyWarningsVisibleChange: vi.fn(),
    liveWsState: "connected",
    liveMicActive: false,
    liveCameraActive: false,
    onLiveToggleMic: vi.fn(),
    onLiveToggleCamera: vi.fn(),
    ...overrides,
  };

  render(<ChatInput {...props} />);
  return props;
}

const qaNodes = vi.hoisted(() => ({
  nodesTree: [
    {
      node_id: "gout",
      label: "痛風",
      parent_ids: [],
      child_ids: [],
      order: 1,
      hidden: false,
      qa_entries: [{ question: "如何預防痛風？", source_path: "knowledge/痛風.csv", hidden: false, image_id: null }],
      children: [],
    },
  ],
  loading: false,
  error: null,
  fetchTree: () => Promise.resolve([]),
}));

vi.mock("../../hooks/useQaNodes", () => ({ useQaNodes: () => qaNodes }));

describe("ChatInput quick Q&A (VH-454)", () => {
  it("puts 快速問答 next to the input and expands the categories above it", () => {
    const onSelectQuickQa = vi.fn();
    renderChatInput({ onSelectQuickQa });
    const toggle = screen.getByRole("button", { name: "快速問答" });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("dialog", { name: "快速問答分類" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /痛風/ }));
    fireEvent.click(screen.getByRole("button", { name: /如何預防/ }));
    expect(onSelectQuickQa).toHaveBeenCalledWith("痛風 如何預防痛風？");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
  });

  it("collapses again when the button is pressed a second time", () => {
    renderChatInput({ onSelectQuickQa: vi.fn() });
    const toggle = screen.getByRole("button", { name: "快速問答" });
    fireEvent.pointerDown(toggle);
    fireEvent.click(toggle);
    fireEvent.pointerDown(toggle);
    fireEvent.click(toggle);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("lines the button up with the toolbar inside the input box", () => {
    renderChatInput({ onSelectQuickQa: vi.fn() });
    // 工具列 h-8 離框底 pb-3（中線 1.75rem），按鈕 h-10 要 mb-2 才同一條中線。
    const toggle = screen.getByRole("button", { name: "快速問答" });
    expect(toggle.className).toContain("mb-2");
    expect(toggle.className).toContain("h-10");
  });

    it("leaves the button out when no handler is given", () => {
    renderChatInput();
    expect(screen.queryByRole("button", { name: "快速問答" })).toBeNull();
  });

  it("widens the bar for the button so the input box keeps its original width", () => {
    renderChatInput({ onSelectQuickQa: vi.fn() });
    expect(screen.getByRole("textbox").closest(".mx-auto")?.className).toContain("max-w-[55rem]");
    cleanup();
    renderChatInput();
    expect(screen.getByRole("textbox").closest(".mx-auto")?.className).toContain("max-w-3xl");
  });
});

describe("ChatInput", () => {
  it("uses the primary send button to submit when not sending", () => {
    const props = renderChatInput();

    fireEvent.click(screen.getByRole("button", { name: "送出訊息" }));

    expect(props.onSubmit).toHaveBeenCalledTimes(1);
    expect(props.onStopStreaming).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "停止回覆" })).toBeNull();
  });

  it("morphs the send button into the stop action while sending", () => {
    const props = renderChatInput({ sending: true });

    fireEvent.click(screen.getByRole("button", { name: "停止回覆" }));

    expect(props.onStopStreaming).toHaveBeenCalledTimes(1);
    expect(props.onSubmit).not.toHaveBeenCalled();
    expect(screen.getByTitle("停止回覆")).not.toBeNull();
  });

  it("does not show the legacy regex privacy warning anymore", () => {
    renderChatInput({ input: "call me at 0912345678" });

    expect(screen.queryByText("This message may contain personal information.")).toBeNull();
  });

  it("renders the privacy warning toggle and forwards changes", () => {
    const props = renderChatInput({ privacyWarningsVisible: true });

    fireEvent.click(screen.getByRole("checkbox", { name: "顯示隱私警告" }));

    expect(props.onPrivacyWarningsVisibleChange).toHaveBeenCalledWith(false);
  });

  it("renders the live camera toggle and forwards clicks", () => {
    const props = renderChatInput({ mode: "live", cameraAvailable: true });

    fireEvent.click(screen.getByRole("button", { name: "開鏡頭" }));

    expect(props.onLiveToggleCamera).toHaveBeenCalledTimes(1);
  });

  it("hides the camera toggle when the vision service is off", () => {
    // 沒開 VLM 時按鈕整個不出現，不是 disabled——看得到卻點不了的按鈕只會
    // 讓人一直問為什麼。沒傳 cameraAvailable（還沒問到結果）也一樣不顯示。
    renderChatInput({ mode: "live", cameraAvailable: false });
    expect(screen.queryByRole("button", { name: "開鏡頭" })).toBeNull();
  });

});

describe("ChatInput layout", () => {
  it("keeps the toolbar out of the textarea instead of overlaying it", () => {
    // 工具列疊在 textarea 上要靠 padding-bottom 預留高度；控制項一多（回覆深度、
    // TTS、ASR 引擎、隱私）換行就會蓋住正在打的字，使用者回報過打不了字。
    renderChatInput({ mode: "text" });
    const textarea = screen.getByRole("textbox");
    const toolbar = textarea.nextElementSibling as HTMLElement;

    expect(toolbar).not.toBeNull();
    expect(toolbar.className).not.toMatch(/\babsolute\b/);
    expect(textarea.className).not.toMatch(/\bpb-12\b/);
  });
});

// isComposing：一般瀏覽器選字中；229：Safari 在組字結束後才送來的確認鍵。
describe.each([
  ["composing", { isComposing: true }],
  ["Safari's late confirm key", { keyCode: 229 }],
])("ChatInput while an input method owns the key (%s)", (_name, ime) => {
  it("does not send the half-typed text", () => {
    const { onSubmit } = renderChatInput({ input: "ㄋㄧˇ" });
    const textarea = screen.getByRole("textbox");

    fireEvent.keyDown(textarea, { key: "Enter", ...ime });
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.keyDown(textarea, { key: "Enter" });
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("does not pick a slash command or walk the history", () => {
    const onHistoryKeyDown = vi.fn(() => true);
    const { onPickSlash } = renderChatInput({
      input: "/ㄋ", slashOpen: true, onHistoryKeyDown,
      slashMatches: [{ id: "help", name: "help", description: "" }] as never,
    });
    const textarea = screen.getByRole("textbox");

    fireEvent.keyDown(textarea, { key: "Enter", ...ime });
    fireEvent.keyDown(textarea, { key: "ArrowUp", ...ime });
    expect(onPickSlash).not.toHaveBeenCalled();
    expect(onHistoryKeyDown).not.toHaveBeenCalled();
  });
});
