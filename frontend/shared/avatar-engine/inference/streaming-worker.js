// Rust owns the incremental log-mel features and recurrent state. Each 40 ms
// output belongs to the sound three steps earlier.
/* global self */

const assetBase = self.AVATAR_ENGINE_BASE || self.location?.href?.replace(/[^/]*$/, '') || './';

const SPEAKING = 6; // bsVec slot that tells speech with shut lips from the controller's all-zero stop
const COEFFICIENTS = 6;
const MAX_PCM_CAPACITY = 2000; // Hard safety boundary
const MAX_UNCONSUMED_PCM_SAMPLES = 160000; // 10.0s bounded capacity limit (160k samples at 16kHz)
let totalQueuedPcmSamples = 0;

let model = null;
let activeGeneration = -1;
let currentStep = 0;
let nextExpectedSequence = 0;
let isPumpRunning = false;
let isDraining = false;
const pcmQueue = []; // FIFO of { generation, sequence, pcm }

async function initSession(modelPath) {
  if (model) return 0;
  // Minimal module with (drop (i8x16.splat (i32.const 0))). Probe separately
  // so corrupt model downloads are not reported as unsupported browsers.
  const simd = Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0, 1, 4, 1, 96, 0, 0, 3, 2, 1, 0,
    10, 9, 1, 7, 0, 65, 0, 253, 15, 26, 11,
  );
  if (!globalThis.WebAssembly?.validate?.(simd)) {
    throw Object.assign(
      new Error('This browser does not support WebAssembly SIMD, required by the experimental mouth engine.'),
      { permanent: true },
    );
  }
  const started = performance.now();
  // The model may be cached for a day, while this worker is always current: ask whether it still matches.
  const response = await fetch(modelPath || assetBase + '../models/mouth-model.wasm', { cache: 'no-cache' });
  if (!response.ok) throw new Error(`Mouth model unavailable: HTTP ${response.status}`);
  const { instance } = await WebAssembly.instantiate(await response.arrayBuffer(), {
    env: { abort() { throw new Error('Mouth model aborted'); } },
  });
  const exports = instance.exports;
  for (const name of ['init', 'reset', 'append', 'pcmCapacity', 'pcmPtr', 'stepsPtr']) {
    if (typeof exports[name] !== 'function') throw new Error('Mouth model missing ' + name);
  }
  exports.init();
  const capacity = exports.pcmCapacity();
  if (!Number.isInteger(capacity) || capacity <= 0) throw new Error('Invalid mouth model PCM capacity');
  model = { ...exports, capacity };
  return performance.now() - started;
}

function pcmLength(pcm) {
  return (pcm && (pcm.length || pcm.byteLength / 2)) || 0;
}

/** Discarded audio no longer waits for inference, so it leaves the backlog count too. */
function discardPcm(item) {
  totalQueuedPcmSamples = Math.max(0, totalQueuedPcmSamples - pcmLength(item.pcm));
}

function resetUtteranceState(generation) {
  activeGeneration = generation;
  model?.reset();
  currentStep = 0;
  nextExpectedSequence = 0;
  isDraining = false;
  // Purge any pcmQueue items from old generations
  for (let i = pcmQueue.length - 1; i >= 0; i -= 1) {
    if (pcmQueue[i].generation !== generation) {
      discardPcm(pcmQueue.splice(i, 1)[0]);
    }
  }
}

function appendPcm(pcm, generation) {
  for (let offset = 0; offset < pcm.length && generation === activeGeneration; offset += model.capacity) {
    const batch = pcm.subarray(offset, offset + model.capacity);
    const start = performance.now();
    new Int16Array(model.memory.buffer, model.pcmPtr(), batch.length).set(batch);
    const count = model.append(batch.length);
    if (!count) continue;
    const inferDurationMs = (performance.now() - start) / count;
    const steps = new Float32Array(model.memory.buffer, model.stepsPtr(), count * COEFFICIENTS);
    for (let i = 0; i < count && generation === activeGeneration; i++) {
      const stepIndex = currentStep++;
      const coefficients = Array.from(steps.subarray(i * COEFFICIENTS, (i + 1) * COEFFICIENTS));
      if (!coefficients.every(Number.isFinite)) {
        self.postMessage({ type: 'ERROR', generation, error: 'Invalid mouth model output pose' });
        continue;
      }
      const bsVec = new Array(12).fill(0);
      bsVec.splice(0, COEFFICIENTS, ...coefficients);
      bsVec[SPEAKING] = 1;
      self.postMessage({ type: 'BS_FRAME', generation, stepIndex, bsVec, coefficients, inferDurationMs });
    }
  }
}

function pump() {
  if (isPumpRunning || activeGeneration < 0) return;
  isPumpRunning = true;
  try {
    while (pcmQueue.length) {
      const item = pcmQueue.shift();
      discardPcm(item);
      const { generation, sequence, pcm } = item;
      if (generation !== activeGeneration) continue;
      if (sequence !== nextExpectedSequence) {
        self.postMessage({
          type: 'WARN', generation,
          message: `Sequence mismatch in worker: expected ${nextExpectedSequence}, got ${sequence}`,
        });
      }
      nextExpectedSequence = sequence + 1;
      try {
        appendPcm(pcm instanceof Int16Array ? pcm : new Int16Array(pcm.buffer || pcm), generation);
      } catch (err) {
        self.postMessage({ type: 'ERROR', generation, error: err.message || String(err) });
      }
    }
    if (isDraining) {
      isDraining = false;
      self.postMessage({ type: 'STREAM_DRAINED', generation: activeGeneration, totalSteps: currentStep });
    }
  } finally {
    isPumpRunning = false;
  }
}

if (typeof self !== 'undefined') {
  self.onmessage = async (event) => {
    const data = event.data;
    if (!data || !data.type) return;

    switch (data.type) {
      case 'INIT': {
        try {
          const loadMs = await initSession(data.modelPath);
          self.postMessage({ type: 'INIT_READY', loadMs });
        } catch (err) {
          self.postMessage({
            type: 'ERROR', permanent: err.permanent === true, error: `Init error: ${err.message || String(err)}`,
          });
        }
        break;
      }

      case 'BEGIN_STREAM': {
        const { generation, utteranceId } = data;
        resetUtteranceState(generation);
        self.postMessage({ type: 'STREAM_BEGUN', generation, utteranceId });
        pump();
        break;
      }

      case 'APPEND_PCM': {
        const { generation, sequence, pcm } = data;
        if (generation !== activeGeneration) {
          // Drop stale generation immediately
          return;
        }

        const pcmLen = pcmLength(pcm);
        if (totalQueuedPcmSamples + pcmLen > MAX_UNCONSUMED_PCM_SAMPLES || pcmQueue.length > MAX_PCM_CAPACITY) {
          self.postMessage({
            type: 'ERROR',
            generation,
            error: `Worker PCM queue overflow: unconsumed samples ${totalQueuedPcmSamples + pcmLen} exceeded limit ${MAX_UNCONSUMED_PCM_SAMPLES}`,
          });
          return;
        }

        totalQueuedPcmSamples += pcmLen;
        pcmQueue.push({ generation, sequence, pcm });

        pump();
        break;
      }

      case 'END_STREAM': {
        const { generation } = data;
        if (generation !== activeGeneration) return;
        isDraining = true;
        pump();
        break;
      }

      case 'STOP': {
        const { generation } = data;
        if (generation === activeGeneration || generation === undefined) {
          activeGeneration = -1;
          pcmQueue.length = 0;
          totalQueuedPcmSamples = 0;
          isDraining = false;
          self.postMessage({ type: 'STREAM_STOPPED', generation });
        }
        break;
      }

      case 'RESET': {
        activeGeneration = -1;
        pcmQueue.length = 0;
        totalQueuedPcmSamples = 0;
        currentStep = 0;
        isDraining = false;
        break;
      }

      default:
        console.warn('[StreamingWorker] Unknown message type:', data.type);
    }
  };
}
