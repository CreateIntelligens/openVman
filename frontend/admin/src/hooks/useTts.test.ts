import { act, renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { openSpeechStream, synthesizeSpeech } from "../api";
import { useTts } from "./useTts";

vi.mock("../api", () => ({
  openSpeechStream: vi.fn(),
  synthesizeSpeech: vi.fn(),
}));
vi.mock("../utils/scopedStorage", () => ({ readScoped: () => null }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("a cancelled request cannot clear playback of the next reply", async () => {
  const play = vi.fn().mockResolvedValue(undefined);
  const pause = vi.fn();
  vi.stubGlobal("Audio", class {
    play = play;
    pause = pause;
  });
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
  vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  let rejectFirst!: (reason: Error) => void;
  vi.mocked(openSpeechStream)
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectFirst = reject; }))
    .mockResolvedValueOnce(new Response(null));
  vi.mocked(synthesizeSpeech).mockResolvedValueOnce({ audio: new ArrayBuffer(16) });
  const { result } = renderHook(() => useTts(false));
  let first!: Promise<void>;
  act(() => { first = result.current.playTts("第一句", 1); });
  await waitFor(() => expect(openSpeechStream).toHaveBeenCalledTimes(1));
  await act(() => result.current.playTts("第二句", 2));
  expect(play).toHaveBeenCalledOnce();
  await act(async () => {
    rejectFirst(new Error("aborted"));
    await first;
  });
  expect(result.current.playingIndex).toBe(2);
  act(() => result.current.stopAudio());
  expect(pause).toHaveBeenCalledOnce();
  expect(result.current.playingIndex).toBeNull();
});
