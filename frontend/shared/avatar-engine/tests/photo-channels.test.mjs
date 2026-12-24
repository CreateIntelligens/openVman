import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { LATENT_REST, decodeMouthPose } from '../character-adapter.mjs';
import { COST, FIELD, GRAM, TO_CHANNELS } from '../photo/channel-table.mjs';
import { CHANNELS, ChannelSolver, lipField } from '../photo/channels.mjs';

const fixture = JSON.parse(await readFile(new URL('./fixtures/photo-channels.json', import.meta.url)));
const correlation = (a, b) => {
  const mean = x => x.reduce((p, q) => p + q, 0) / x.length, A = mean(a), B = mean(b);
  let both = 0, one = 0, two = 0;
  a.forEach((x, i) => { both += (x - A) * (b[i] - B); one += (x - A) ** 2; two += (b[i] - B) ** 2; });
  return both / Math.sqrt(one * two);
};

test('the lip table is the one the v2 mouth is drawn with', () => {
  // LIP_FIELD is private to the v2 adapter; what it decodes from each control gives a changed table away.
  for (let k = 0; k < FIELD.length; k++) {
    const controls = [...LATENT_REST];
    controls[k] = 1;
    const pose = decodeMouthPose(controls), rest = decodeMouthPose(LATENT_REST);
    assert.ok(Math.abs((pose.jaw - rest.jaw) - FIELD[k][15] * 0.5) < 2e-4, `control ${k}: jaw ${pose.jaw - rest.jaw}, table ${FIELD[k][15] * 0.5}`);
  }
});

test('the tables fit together', () => {
  assert.deepEqual([FIELD.length, FIELD[0].length, TO_CHANNELS.length, TO_CHANNELS[0].length, GRAM.length, GRAM[0].length, COST.length], [6, 20, 20, 14, 14, 14, 14]);
  assert.deepEqual(CHANNELS, fixture.channels);
  GRAM.forEach((row, i) => row.forEach((value, j) => assert.ok(Math.abs(value - GRAM[j][i]) < 1e-4)));
});

test('step by step the mouth is the one fitted to the whole sentence at once', () => {
  const solver = new ChannelSolver(), live = fixture.controls.map(row => solver.step(row));
  const jaw = CHANNELS.indexOf('jawOpen'), pucker = CHANNELS.indexOf('mouthPucker');
  for (const [channel, least] of [[jaw, 0.98], [pucker, 0.97]]) {
    const r = correlation(live.map(w => w[channel]), fixture.offline.map(w => w[channel]));
    assert.ok(r > least, `${CHANNELS[channel]}: ${r}`);
  }
  assert.ok(live.every(w => w.every(v => v >= 0 && v <= 1)));
});

test('a mouth at rest stays shut, and a new sentence owes nothing to the last', () => {
  const solver = new ChannelSolver(), rest = LATENT_REST.slice(0, 6);
  assert.ok(solver.step(rest).every(v => v === 0));
  const loud = fixture.controls.reduce((a, b) => (Math.hypot(...a) > Math.hypot(...b) ? a : b)), fresh = [...new ChannelSolver().step(loud)];
  solver.step(loud.map(v => -v));
  solver.reset();
  assert.deepEqual([...solver.step(loud)], fresh);
});

test('no controls push one lip through the other or fold them', () => {
  for (const scale of [1, 5, 40]) for (const row of fixture.controls) {
    const field = lipField(row.map(v => v * scale));
    assert.ok(field.every(Number.isFinite));
    assert.ok(field[5] - field[0] > -0.02, `lips crossed by ${field[0] - field[5]}`);
    assert.ok(Math.max(...field.map(Math.abs)) < 1.5);
  }
});
