import assert from "node:assert/strict";
import test from "node:test";

import { AvatarEngine } from "../index.mjs";
import { StreamingPlaybackController } from "../inference/streaming-playback.mjs";

globalThis.requestAnimationFrame ??= () => 0;
globalThis.cancelAnimationFrame ??= () => {};

function playing(seconds) {
  const starts = [];
  const audioContext = {
    currentTime: 0,
    createBufferSource: () => ({
      connect() {}, disconnect() {}, stop() {},
      start(at) { starts.push(at); },
    }),
  };
  const controller = new StreamingPlaybackController({ audioContext, outputNode: {} });
  const chunks = Math.round(seconds / 0.04);
  controller.audioQueue = Array.from({ length: chunks }, (_, index) => ({
    sequence: index, startSample: index * 640,
    pcm: new Int16Array(640), audioBuffer: {}, duration: 0.04,
  }));
  controller.bsTimeline = Array.from({ length: chunks + 4 }, () => new Float32Array(12));
  controller.state = "playing";
  return { controller, audioContext, starts };
}

test("enough audio is scheduled to survive a host page that blocks for half a second", () => {
  const { controller, starts } = playing(2);
  controller.schedulePendingAudio();
  assert.ok(controller.nextAudioTime >= 0.9, `only ${controller.nextAudioTime}s scheduled`);
  assert.ok(starts.length < 50, "the rest stays queued so backpressure still applies");
});

test("bufferedSeconds counts queued and scheduled audio that was not heard yet", () => {
  const { controller, audioContext } = playing(2);
  const read = () => Object.getOwnPropertyDescriptor(AvatarEngine.prototype, "bufferedSeconds")
    .get.call({ controller, audioContext });
  assert.ok(Math.abs(read() - 2) < 1e-6);
  controller.schedulePendingAudio();
  assert.ok(Math.abs(read() - 2) < 1e-6);
  audioContext.currentTime = 0.5;
  assert.ok(Math.abs(read() - 1.5) < 1e-6);
});
