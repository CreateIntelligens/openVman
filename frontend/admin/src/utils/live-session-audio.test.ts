import { describe, expect, it, vi } from "vitest";

import { queueLiveAudioChunk, stopLivePlayback } from "./live-session-audio";

function makeContext() {
  const buffer = { duration: 0.5, sampleRate: 16000, length: 8000, numberOfChannels: 1 } as unknown as AudioBuffer;
  const source = { buffer: null as AudioBuffer | null, connect: vi.fn(), start: vi.fn(), onended: null as null | (() => void) };
  const context = {
    state: "running",
    currentTime: 0,
    destination: { id: "destination" },
    decodeAudioData: vi.fn().mockResolvedValue(buffer),
    createBufferSource: () => source,
    resume: vi.fn(),
  } as unknown as AudioContext;
  return { context, source, buffer };
}

function makeRefs(context: AudioContext) {
  return {
    activeSourcesRef: { current: new Set<AudioBufferSourceNode>() },
    audioContextRef: { current: context },
    isPlayingRef: { current: false },
    nextPlaybackTimeRef: { current: 0 },
    playbackGenerationRef: { current: 0 },
    playbackQueueRef: { current: Promise.resolve() },
    playbackUnitsRef: { current: 0 },
  };
}

describe("queueLiveAudioChunk", () => {
  it("plays directly and clears playback state on completion", async () => {
    const { context, source } = makeContext();
    const refs = makeRefs(context);

    const onPlayingChange = vi.fn();
    queueLiveAudioChunk(
      { event: "server_stream_chunk", text: "", audio_base64: "AAAA" } as never,
      refs,
      { onError: vi.fn(), onPlayingChange },
    );
    await refs.playbackQueueRef.current;

    expect(source.start).toHaveBeenCalled();
    expect(onPlayingChange).toHaveBeenCalledWith(true);
    source.onended?.();
    expect(onPlayingChange).toHaveBeenLastCalledWith(false);
    expect(source.connect).toHaveBeenCalledWith(context.destination);
  });
});

it("does not restart a chunk interrupted during decoding", async () => {
  const { context, source, buffer } = makeContext();
  const refs = makeRefs(context);
  const onPlayingChange = vi.fn();
  vi.mocked(context.decodeAudioData).mockImplementationOnce(async () => {
    stopLivePlayback(refs, { onPlayingChange });
    return buffer;
  });
  queueLiveAudioChunk(
    { event: "server_stream_chunk", text: "", audio_base64: "AAAA" } as never,
    refs,
    { onPlayingChange, onError: vi.fn() },
  );
  await refs.playbackQueueRef.current;
  expect(source.start).not.toHaveBeenCalled();
  expect(onPlayingChange).toHaveBeenLastCalledWith(false);
});
