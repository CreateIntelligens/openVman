import assert from 'node:assert/strict';
import { test } from 'node:test';
import { CharacterBinding, LATENT_REST, MouthDynamics, decodeMouthPose, loadCharacter } from '../character-adapter.mjs';
import { DEFAULT_TUNING, MOUTH_TUNING, resolveTuning } from '../tuning.mjs';

const A = [4.02, -0.04, 1.56, -0.36, -1.24, -1.56, 1], U = [0.25, -5.32, 6.15, -0.15, 1.3, -4.59, 1];
const M = [0.48, -1.27, 0.46, -1.88, -2.21, -0.87, 1];
const loop = (rx, ry, lift) => Array.from({ length: 20 }, (_, i) => {
  const angle = i * Math.PI / 10, x = -Math.cos(angle);
  return [90 + x * rx, 85 - Math.sin(angle) * ry - lift * x * x];
}).flat();
/** A mouth under a narrow nose with its corners up: a shut smile, so every control has work to do. */
const smiling = () => {
  const face = Array.from({ length: 468 }, () => [90, 60]).flat();
  const put = (id, x, y) => { face[id * 2] = x; face[id * 2 + 1] = y; };
  [172, 136, 150, 149, 176, 148, 152, 377, 400, 378, 379, 365, 397]
    .forEach((id, k) => put(id, 90 + (k - 6) * 8, 144 - Math.abs(k - 6) * 3));
  [216, 206, 207, 205].forEach(id => put(id, 40, 80));
  [436, 426, 427, 425].forEach(id => put(id, 140, 80));
  put(2, 90, 62); put(129, 65, 60); put(358, 115, 60);
  return { region: [100, 200, 280, 380], outer: loop(36, 12, 6), inner: loop(31, 0.7, 6), eyeSpan: 125, face };
};
const draw = async (controls, tuning) => {
  const binding = new CharacterBinding({ ...await loadCharacter(), frames: [smiling()] }, resolveTuning(tuning));
  const g = binding.update(0, controls), at = i => [g.skin[i * 7], g.skin[i * 7 + 1]];
  return { g, gap: at(60)[1] - at(20)[1], width: at(40)[0] - at(0)[0], corner: at(0)[1], lower: at(80 + 60)[1] - at(60)[1],
    skin: g.skin.slice() };
};

test('missing, broken and extreme values all end up inside the limits', () => {
  assert.equal(DEFAULT_TUNING.opening, 1.8);
  assert.deepEqual(MOUTH_TUNING.opening.suggested, [1.5, 2]);
  assert.deepEqual(resolveTuning(), DEFAULT_TUNING);
  assert.deepEqual(resolveTuning(null), DEFAULT_TUNING);
  assert.deepEqual(resolveTuning({ opening: NaN, lips: '2', speed: undefined, unknown: 9 }), DEFAULT_TUNING);
  for (const [name, { initial, min, max, suggested: [low, high] }] of Object.entries(MOUTH_TUNING)) {
    assert.ok(min <= low && low <= initial && initial <= high && high <= max, name);
    assert.equal(resolveTuning({ [name]: -1e9 })[name], min);
    assert.equal(resolveTuning({ [name]: 1e9 })[name], max);
  }
});

test('each control changes what it is named for', async () => {
  const [a, u] = [await draw(A), await draw(U)];
  assert.ok((await draw(A, { opening: 1.5 })).gap < a.gap * 0.9, 'opening');
  assert.ok((await draw(A, { lips: 1.2 })).lower > a.lower * 1.15, 'lips');
  assert.ok((await draw(U, { rounding: 1.6 })).width < u.width - 1, 'rounding');
  const kept = await draw(A, { relax: 0 });
  assert.ok(kept.corner < a.corner - 2 && kept.width > a.width + 4, 'relax: the smile stays');
  const more = (await draw(A, { teeth: 1.3 })).g.dental;
  assert.ok(more.lowerEdge < a.g.dental.lowerEdge, 'teeth');
  const reach = speed => { const d = new MouthDynamics(); return d.step(decodeMouthPose(A), 0.02 * speed).gap; };
  assert.ok(reach(1.5) > reach(1) * 1.1, 'speed');
});

test('with the teeth turned right down neither row reaches into the opening', async () => {
  const wide = A.map((value, k) => (k < 6 ? value * 2 : value)), { g } = await draw(wide, { teeth: 0 }), { dental } = g;
  const lowerLip = dental.upperLip + g.gap / g.width;
  // Each edge is drawn over about a hundredth of the mouth's width, half of it on either side.
  assert.ok(dental.upperEdge < dental.upperLip - 0.015, `upper ${dental.upperEdge - dental.upperLip}`);
  assert.ok(dental.lowerEdge > lowerLip + 0.015, `lower ${dental.lowerEdge - lowerLip}`);
});

test('no opening setting parts the lips on m, b or p, and none moves a mouth that is at rest', async () => {
  const rest = await draw(new Float32Array(12));
  for (const [name, { min, max }] of Object.entries(MOUTH_TUNING)) for (const value of [min, max]) {
    assert.deepEqual((await draw(new Float32Array(12), { [name]: value })).skin, rest.skin, `${name} ${value}`);
    assert.ok((await draw(M, { [name]: value })).gap < 1, `${name} ${value}: ${(await draw(M, { [name]: value })).gap}`);
  }
});

test('every control at its limit, alone and together, keeps the lips in order and the mesh finite', async () => {
  const names = Object.keys(MOUTH_TUNING);
  for (let mask = 0; mask < 2 ** names.length; mask++) {
    const tuning = Object.fromEntries(names.map((name, k) => [name, MOUTH_TUNING[name][mask >> k & 1 ? 'max' : 'min']]));
    for (const sound of [A, U, M, LATENT_REST]) {
      const { g } = await draw(sound, tuning), y = i => g.skin[i * 7 + 1], x = i => g.skin[i * 7];
      assert.ok(g.skin.every(Number.isFinite) && g.cavity.every(Number.isFinite));
      for (let i = 1; i < 40; i++) {
        assert.ok(y(80 - i) - y(i) > -0.7, `lips cross at ${i}: ${JSON.stringify(tuning)}`);
        // Right beside the corner the two edges already swap by a fraction of a unit untuned.
        if (i > 1 && i < 39) assert.ok(y(80 + i) < y(i) && y(80 + 80 - i) > y(80 - i), `a lip turns inside out at ${i}: ${JSON.stringify(tuning)}`);
        assert.ok(x(i) > x(i - 1), `the lip line folds at ${i}: ${JSON.stringify(tuning)}`);
      }
    }
  }
});
