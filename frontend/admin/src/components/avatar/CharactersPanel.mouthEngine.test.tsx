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

function renderPanel(
  characters: AvatarCharacter[], onMouthEngineChange = vi.fn(), canManage = true, onMakeGnm = vi.fn(),
) {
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
      onMakeGnm={onMakeGnm}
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
    expect(screen.getByText("（還沒有 v2 嘴型、gnm 照片人物資料）")).toBeTruthy();
  });

  it("switches a character that has render data", () => {
    const onChange = renderPanel([character({ has_render_data: true, mouth_engine: "original" })]);
    fireEvent.change(screen.getByLabelText(/嘴型/), { target: { value: "v2" } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ char_id: "hero" }), "v2");
  });

  it("offers only the engines the character has data for", () => {
    const onChange = renderPanel([character({ has_gnm_data: true })]);
    const select = screen.getByLabelText(/嘴型/) as HTMLSelectElement;
    expect(select.disabled).toBe(false);
    expect([...select.options].map((option) => [option.value, option.disabled])).toEqual([
      ["original", false], ["v2", true], ["gnm", false],
    ]);
    expect(screen.getByText("（還沒有 v2 嘴型資料）")).toBeTruthy();
    fireEvent.change(select, { target: { value: "gnm" } });
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ char_id: "hero" }), "gnm");
  });

  it("says nothing is missing when both are there", () => {
    renderPanel([character({ has_render_data: true, has_gnm_data: true, mouth_engine: "gnm" })]);
    expect((screen.getByLabelText(/嘴型/) as HTMLSelectElement).value).toBe("gnm");
    expect(screen.queryByText(/還沒有/)).toBeNull();
  });

  it("is hidden from accounts that cannot manage characters", () => {
    renderPanel([character({ has_render_data: true })], vi.fn(), false);
    expect(screen.queryByLabelText(/嘴型/)).toBeNull();
  });
});

describe("CharactersPanel gnm button", () => {
  it("hands over the chosen photo and can be given the same one again", () => {
    const onMakeGnm = vi.fn();
    renderPanel([character({})], vi.fn(), true, onMakeGnm);
    expect(screen.getByRole("button", { name: "產生 gnm hero" }).textContent).toBe("產生 gnm");
    const input = screen.getByLabelText("hero 的 gnm 照片") as HTMLInputElement;
    expect(input.accept).toBe(".png,.jpg,.jpeg,.webp");
    const photo = new File(["x"], "me.png", { type: "image/png" });
    fireEvent.change(input, { target: { files: [photo] } });
    expect(onMakeGnm).toHaveBeenCalledWith(expect.objectContaining({ char_id: "hero" }), photo);
    expect(input.value).toBe("");
  });

  it("says when there is one already, and is only for those who manage characters", () => {
    renderPanel([character({ has_gnm_data: true })]);
    expect(screen.getByRole("button", { name: "產生 gnm hero" }).textContent).toBe("重做 gnm");
    document.body.innerHTML = "";
    renderPanel([character({})], vi.fn(), false);
    expect(screen.queryByRole("button", { name: "產生 gnm hero" })).toBeNull();
  });
});
