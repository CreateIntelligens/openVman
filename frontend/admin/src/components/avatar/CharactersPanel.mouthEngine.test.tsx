import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import CharactersPanel from "./CharactersPanel";
import type { AvatarCharacter } from "../../api";

function character(overrides: Partial<AvatarCharacter>): AvatarCharacter {
  return {
    char_id: "hero", label: "主角", has_video: true, has_data: true,
    size_bytes: 1024, updated_at: "", ...overrides,
  };
}

function renderPanel(characters: AvatarCharacter[], onMouthEngineChange = vi.fn(), canManage = true) {
  render(
    <CharactersPanel
      characters={characters}
      loading={false}
      uploading={false}
      uploadId=""
      uploadLabel=""
      videoFile={null}
      dataFile={null}
      onUploadIdChange={() => {}}
      onUploadLabelChange={() => {}}
      onVideoChange={() => {}}
      onDataChange={() => {}}
      onUpload={() => {}}
      onTry={() => {}}
      onRename={() => {}}
      onDelete={() => {}}
      onMouthEngineChange={onMouthEngineChange}
      canManage={canManage}
    />,
  );
  return onMouthEngineChange;
}

describe("CharactersPanel mouth engine", () => {
  it("defaults to the original engine and is locked without render data", () => {
    renderPanel([character({})]);
    const select = screen.getByLabelText(/嘴型/) as HTMLSelectElement;
    expect(select.value).toBe("original");
    expect(select.disabled).toBe(true);
    expect(screen.getByText("（還沒有實驗嘴型資料）")).toBeTruthy();
  });

  it("switches a character that has render data", () => {
    const onChange = renderPanel([character({ has_render_data: true, mouth_engine: "original" })]);
    fireEvent.change(screen.getByLabelText(/嘴型/), { target: { value: "experimental" } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ char_id: "hero" }), "experimental");
  });

  it("is hidden from accounts that cannot manage characters", () => {
    renderPanel([character({ has_render_data: true })], vi.fn(), false);
    expect(screen.queryByLabelText(/嘴型/)).toBeNull();
  });
});
