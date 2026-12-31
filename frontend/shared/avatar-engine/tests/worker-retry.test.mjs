import assert from "node:assert/strict";
import test from "node:test";

import { StreamingPlaybackController } from "../inference/streaming-playback.mjs";

globalThis.requestAnimationFrame ??= () => 0;
globalThis.cancelAnimationFrame ??= () => {};

/** A controller whose workers answer INIT in turn with each of these. */
function booting(...answers) {
  const workers = [];
  const controller = new StreamingPlaybackController({
    audioContext: { currentTime: 0, state: "running" }, outputNode: {}, deferResume: true, retryDelayMs: 1,
    createWorker() {
      const answer = answers[workers.length];
      const worker = {
        terminated: false,
        terminate() { this.terminated = true; },
        postMessage() { queueMicrotask(() => answer(worker)); },
      };
      workers.push(worker);
      return worker;
    },
  });
  return { controller, workers };
}
const ready = (worker) => worker.onmessage({ data: { type: "INIT_READY", loadMs: 1 } });
const scriptLost = (worker) => worker.onerror({ message: "NetworkError: importScripts failed to load" });
const modelLost = (worker) => worker.onmessage({ data: { type: "ERROR", error: "Init error: Failed to fetch" } });
const unsupported = (worker) => worker.onmessage({ data: { type: "ERROR", permanent: true, error: "Init error: no SIMD" } });

for (const [what, lost] of [["script", scriptLost], ["model", modelLost]]) {
  test(`a dropped connection while the worker's ${what} loads is tried once more`, async () => {
    const { controller, workers } = booting(lost, ready);
    await controller.initialize();
    assert.equal(controller.state, "ready");
    assert.deepEqual(workers.map((worker) => worker.terminated), [true, false]);
  });
}

test("a second failure is reported, so the page can fall back to the original engine", async () => {
  const { controller, workers } = booting(modelLost, modelLost, ready);
  await assert.rejects(controller.initialize(), /Failed to fetch/);
  assert.equal(workers.length, 2);
});

test("a browser that cannot run the model is not asked twice", async () => {
  const { controller, workers } = booting(unsupported, ready);
  await assert.rejects(controller.initialize(), /no SIMD/);
  assert.equal(workers.length, 1);
});

test("closing the engine while it waits to try again starts no new worker", async () => {
  const { controller, workers } = booting(scriptLost, ready);
  controller.options.retryDelayMs = 30;
  const started = controller.initialize();
  setTimeout(() => controller.dispose(), 5);
  await assert.rejects(started);
  assert.equal(workers.length, 1);
});
