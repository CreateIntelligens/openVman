import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';
import { StreamingFbank } from '../inference/streaming-fbank.mjs';
import { StreamingPlaybackController } from '../inference/streaming-playback.mjs';

const source = await readFile(new URL('../inference/streaming-worker.js', import.meta.url), 'utf8');
const wasm = await readFile(new URL('../assets/models/mouth-model.wasm', import.meta.url));

function workerHarness(runtime = WebAssembly, status = 200) {
  const messages = [];
  const self = {
    location: { href: 'https://engine.example/inference/streaming-worker.js' },
    postMessage: message => messages.push(structuredClone(message)),
  };
  const fetch = async () => new Response(wasm, { status });
  vm.runInNewContext(source, { self, fetch, WebAssembly: runtime, Int16Array, performance, console });
  return { messages, send: data => self.onmessage({ data }) };
}

function mockRuntime(exports) {
  return {
    validate: WebAssembly.validate,
    instantiate: async () => ({ instance: { exports } }),
  };
}

for (const [runtime, status, error] of [
  [WebAssembly, 404, /HTTP 404/],
  [{ validate: () => false }, 200, /WebAssembly SIMD/],
  [mockRuntime({ init() {}, reset() {}, step() {} }), 200, /append/],
]) {
  test(`real worker rejects unavailable dependency ${error} before reporting ready`, async () => {
    const { send, messages } = workerHarness(runtime, status);
    await send({ type: 'INIT' });
    assert.deepEqual(messages.map(m => m.type), ['ERROR']);
    assert.match(messages[0].error, error);
  });
}

test('a SIMD initialization failure rejects controller startup', async () => {
  const worker = {
    postMessage(data) { void send(data).then(() => this.onmessage({ data: messages.shift() })); },
  };
  const { send, messages } = workerHarness({ validate: () => false });
  const controller = new StreamingPlaybackController({
    audioContext: { state: 'running' }, createWorker: () => worker,
  });
  await assert.rejects(controller.initialize(), /Init error: .*WebAssembly SIMD/);
});

test('stale audio, overflow, gaps and stop retain their generation boundaries', async () => {
  const { send, messages } = workerHarness();
  await send({ type: 'INIT' });
  await send({ type: 'BEGIN_STREAM', generation: 2 });
  messages.length = 0;
  const append = { type: 'APPEND_PCM', generation: 2, sequence: 3, pcm: new Int16Array(640) };
  await send({ ...append, generation: 1 });
  await send({ type: 'STOP', generation: 1 });
  await send({ ...append, pcm: new Int16Array(160001) });
  await send(append);
  await send({ type: 'STOP', generation: 2 });
  await send(append);
  assert.deepEqual(messages.map(m => m.type), ['ERROR', 'WARN', 'BS_FRAME', 'STREAM_STOPPED']);
  assert.ok(messages.every(m => m.generation === 2));
  assert.match(messages[0].error, /overflow/);
  assert.match(messages[1].message, /expected 0, got 3/);
  assert.equal(messages[2].stepIndex, 0);
});

test('non-finite steps report an error without publishing a broken frame', async () => {
  const memory = new WebAssembly.Memory({ initial: 1 });
  new Float32Array(memory.buffer)[6] = NaN;
  const { send, messages } = workerHarness(mockRuntime({
    memory, init() {}, reset() {}, pcmCapacity: () => 16000, pcmPtr: () => 128,
    append: () => 2, stepsPtr: () => 0,
  }));
  await send({ type: 'INIT' });
  await send({ type: 'BEGIN_STREAM', generation: 7 });
  await send({ type: 'APPEND_PCM', generation: 7, sequence: 0, pcm: new Int16Array(1280) });
  assert.deepEqual(messages.map(m => m.type), ['INIT_READY', 'STREAM_BEGUN', 'BS_FRAME', 'ERROR']);
  assert.equal(messages.at(-1).generation, 7);
  assert.match(messages.at(-1).error, /Invalid mouth model output/);
});

async function referenceSteps(pcm) {
  const { instance } = await WebAssembly.instantiate(wasm);
  const m = instance.exports;
  m.init();
  m.reset();
  const input = new Float32Array(m.memory.buffer, m.inputPtr(), 160);
  const output = new Float32Array(m.memory.buffer, m.outputPtr(), 6);
  const frames = new StreamingFbank().append(pcm);
  const steps = [];
  for (let i = 1; i < frames.length; i += 2) {
    input.set(frames[i - 1]);
    input.set(frames[i], 80);
    m.step();
    steps.push(Array.from(output));
  }
  return steps;
}

test('PCM above 16000 samples and irregular chunks reproduce JS features + step after reset', async () => {
  let seed = 42;
  const random = () => (seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0);
  const pcm = Int16Array.from({ length: 34789 }, (_, i) => i < 3000 ? 0 : random() >>> 16);
  const expected = await referenceSteps(pcm);
  assert.ok(expected.length > 50);
  const { send, messages } = workerHarness();
  await send({ type: 'INIT' });
  assert.equal(messages.shift().type, 'INIT_READY');
  for (const generation of [1, 2]) {
    const utteranceId = 'u' + generation;
    await send({ type: 'BEGIN_STREAM', generation, utteranceId });
    assert.deepEqual(messages.shift(), { type: 'STREAM_BEGUN', generation, utteranceId });
    let sequence = 0;
    for (let offset = 0; offset < pcm.length;) {
      const size = generation === 1 ? pcm.length : 1 + random() % 1741;
      await send({ type: 'APPEND_PCM', generation, sequence: sequence++, pcm: pcm.subarray(offset, offset + size) });
      offset += size;
    }
    await send({ type: 'END_STREAM', generation });
    assert.deepEqual(messages.pop(), { type: 'STREAM_DRAINED', generation, totalSteps: expected.length });
    assert.equal(messages.length, expected.length);
    for (const [stepIndex, values] of expected.entries()) {
      const frame = messages.shift();
      assert.equal(frame.type, 'BS_FRAME');
      assert.equal(frame.generation, generation);
      assert.equal(frame.stepIndex, stepIndex);
      assert.ok(Number.isFinite(frame.inferDurationMs) && frame.inferDurationMs >= 0);
      assert.equal(frame.coefficients.length, 6);
      assert.deepEqual(frame.bsVec, [...frame.coefficients, 1, 0, 0, 0, 0, 0]);
      values.forEach((v, i) => assert.ok(Math.abs(frame.coefficients[i] - v) < 1e-4, `step ${stepIndex}, slot ${i}`));
    }
  }
});

for (const failure of ['onerror', 'onmessageerror']) {
  test(`an initialized worker ${failure} stops live audio and rejects more PCM`, async () => {
    const worker = {
      postMessage(message) {
        if (message.type === 'INIT') queueMicrotask(() => this.onmessage({ data: { type: 'INIT_READY' } }));
      },
    };
    const context = { state: 'running', currentTime: 0 };
    const paints = [];
    const controller = new StreamingPlaybackController({
      audioContext: context, createWorker: () => worker, onFrame: frame => paints.push(frame.bsVec),
    });
    await controller.initialize();
    const handle = controller.beginStream();
    let stops = 0;
    controller.liveSources.add({ stop() { stops++; }, disconnect() {} });
    worker[failure]({ message: 'controlled runtime failure' });
    assert.equal(stops, 1);
    assert.equal(controller.liveSources.size, 0);
    assert.equal(controller.state, 'error');
    assert.ok(paints.at(-1).every(value => value === 0));
    assert.equal(controller.appendPcm(handle, { sequence: 0, startSample: 0, samples: new Int16Array(640) }).status, 'rejected');
  });
}
