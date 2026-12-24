import { writeFileSync } from 'node:fs';
import { MEL_BINS, SAMPLE_RATE, StreamingFbank } from '../../../../frontend/shared/avatar-engine/inference/streaming-fbank.mjs';

let seed = 123456;
const pcm = Int16Array.from({ length: SAMPLE_RATE }, (_, i) => {
  if (i >= 4000 && i < 7200) return 0;
  if (i >= 8000 && i < 8003) return [32767, -32767, -32768][i - 8000];
  seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
  const t = 2 * Math.PI * i / SAMPLE_RATE;
  return Math.round(12000 * Math.sin(193 * t) + 7000 * Math.sin(517 * t)
    + 3000 * Math.sin(3511 * t) + 2000 * (seed / 2 ** 31 - 1));
});

const frames = new StreamingFbank().append(pcm);
const data = Buffer.alloc(8 + pcm.length * 2 + frames.length * MEL_BINS * 4);
let offset = data.writeUInt32LE(pcm.length);
offset = data.writeUInt32LE(frames.length, offset);
for (const sample of pcm) offset = data.writeInt16LE(sample, offset);
for (const frame of frames) {
  for (const value of frame) offset = data.writeFloatLE(value, offset);
}
writeFileSync(new URL('fbank.bin', import.meta.url), data);
