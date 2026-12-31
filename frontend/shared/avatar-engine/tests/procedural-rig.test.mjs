import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFile } from 'node:fs/promises';
import {
  CharacterBinding, LATENT_REST, MouthDynamics, createDentalProfile,
  decodeMouthPose, loadCharacter,
} from '../character-adapter.mjs';
import { prepareTrack, repairTrackingJumps, smoothTracking } from '../lip-track.mjs';

const loop = (rx, ry) => Array.from({ length: 20 }, (_, i) => {
  const angle = i * Math.PI / 10;
  return [90 - Math.cos(angle) * rx, 85 - Math.sin(angle) * ry];
}).flat();
// Lips about a sixth of the mouth width thick, like an unsmiling face: thinner reads as a smile.
const frame = () => ({ region: [100, 200, 280, 380], outer: loop(36, 12), inner: loop(31, 0.7) });
const rig = async () => ({ ...await loadCharacter(), frames: [frame()] });

// Mean output of our model at the middle of each sound (just after the lips meet, for
// bilabial), over 150 aligned Mandarin clips it was not trained on; the last value is the
// speaking flag.
const SOUNDS = {
  bilabial: [0.48, -1.27, 0.46, -1.88, -2.21, -0.87, 1],
  f: [1.76, -1.48, 1.86, 0.17, -1.38, -1.27, 1],
  u: [0.25, -5.32, 6.15, -0.15, 1.3, -4.59, 1],
  y: [0.84, -5.06, 5.42, 0.57, 0.6, -4.98, 1],
  o: [1.82, -4.0, 5.66, -0.21, -0.6, -5.85, 1],
  e: [2.85, -0.89, 1.83, 0.89, -0.97, -2.38, 1],
  i: [3.01, 0.61, 1.05, 1.32, -0.73, -1.45, 1],
  apical: [2.4, -1.13, 1.9, 1.09, -0.28, -2.55, 1],
  retroflex: [2.11, -1.75, 3.46, 1.97, -0.74, -2.44, 1],
  palatal: [3.14, 0.1, 1.55, 1.67, -0.74, -2.15, 1],
  ao: [1.74, -2.78, 5.37, 0.31, -1.16, -3.03, 1],
  ai: [4.56, 0.79, 0.64, -0.57, -0.95, -2.12, 1],
  a: [4.02, -0.04, 1.56, -0.36, -1.24, -1.56, 1],
};

// The widest the model opens: its strongest "a", about twice the average one.
const WIDE = SOUNDS.a.map((value, k) => (k < 6 ? value * 2 : value));

const snapshot = (binding, controls) => {
  const g = binding.update(0, controls);
  const p = index => Array.from(g.skin.subarray(index * 7, index * 7 + 2));
  // The binding reuses its buffers, so keep a copy for comparing poses afterwards.
  return { g, skin: g.skin.slice(), gap: g.gap, width: p(40)[0] - p(0)[0], upper: p(20), lower: p(60), left: p(0), right: p(40) };
};

test('rig is fully generated with no network or source asset input', async () => {
  const previous = globalThis.fetch;
  globalThis.fetch = () => { throw new Error('network forbidden'); };
  try {
    const a = await loadCharacter('/unavailable/rig'), b = await loadCharacter();
    assert.deepEqual(a, b);
    assert.equal(a.profile, 'openvman.procedural-mouth.v1');
    assert.deepEqual(a.atlasSize, [512, 64]);
    assert.equal(a.teeth.length, 512 * 64 * 4);
    assert.ok(a.indices.every(index => index < a.count));
  } finally { globalThis.fetch = previous; }
});

test('only skin the rig can move is replaced; the nose, cheeks and crop edge keep the video', async () => {
  const binding = new CharacterBinding(await rig());
  const g = binding.update(0, SOUNDS.a);
  const changed = (ring, i) => g.skin[((ring + 1) * 80 + i) * 7 + 6];
  for (let i = 0; i < 80; i++) {
    assert.equal(g.skin[i * 7 + 6], 1, `inner lip ${i}`);
    assert.equal(changed(0, i), 1, `outer lip ${i}`);
    assert.equal(changed(4, i), 0, `crop edge ${i}`);
  }
  assert.ok(changed(2, 20) < 0.05, `skin below the nose: ${changed(2, 20)}`);
  assert.ok(changed(2, 60) > 0.9, `chin: ${changed(2, 60)}`);
});

test('the teeth are separate mirrored crowns with rounded edges, not one bar or a ruled fence', () => {
  const [width, height] = [512, 64], profile = createDentalProfile(width, height);
  assert.deepEqual(profile, createDentalProfile(width, height));
  const at = (x, y, c) => profile[(y * width + x) * 4 + c];
  for (let y = 0; y < height; y += 7) for (let x = 0; x < width; x++) for (let c = 0; c < 4; c++)
    assert.equal(at(x, y, c), at(width - 1 - x, y, c), `mirror ${x}/${y}/${c}`);
  // Half way up the crowns: joints that read, none of them black.
  const shade = Array.from({ length: width / 2 }, (_, x) => at(x, 32, 0));
  assert.ok(Math.min(...shade) > 255 * 0.45, `darkest joint ${Math.min(...shade)}`);
  let joints = 0;
  for (let x = 1; x < width / 2 - 1; x++) if (shade[x] < shade[x - 1] && shade[x] <= shade[x + 1] && shade[x] < 190) joints++;
  assert.ok(joints >= 3 && joints <= 6, `${joints} joints a side`);
  // The biting edge steps from crown to crown instead of running straight.
  const edge = x => { let y = 0; while (y < height && at(x, y, 1) < 128) y++; return y; };
  const edges = new Set(Array.from({ length: 200 }, (_, x) => edge(width / 2 - 1 - x)));
  assert.ok(edges.size >= 5, `edge heights ${[...edges]}`);
});

test('the model silence vector is a sealed mouth and the zero sentinel stays the source', async () => {
  const binding = new CharacterBinding(await rig());
  const zero = binding.update(0, new Float32Array(12));
  assert.equal(zero.neutral, true);
  assert.equal(zero.exposure, 0);
  const silence = binding.update(0, LATENT_REST);
  assert.equal(silence.neutral, false, 'model output is never the idle sentinel');
  assert.equal(silence.exposure, 0, 'silence must not reveal the mouth interior');
  // The original's rest is shut, so a pause in speech closes the video's own slight
  // parting and moves the lips no further than that.
  const rest = binding.restFrame(0), quarter = 20, threeQuarter = 60;
  const parting = rest.innerLocal[threeQuarter][1] - rest.innerLocal[quarter][1];
  const shut = parting + binding.innerShift[threeQuarter * 2 + 1] - binding.innerShift[quarter * 2 + 1];
  assert.ok(parting > 1 && shut < 0.31, `silence leaves the lips ${shut} apart`);
  for (let i = 0; i < binding.innerShift.length; i++)
    assert.ok(Math.abs(binding.innerShift[i]) <= parting, 'silence must not move the lips past the seal');
  assert.deepEqual(decodeMouthPose(LATENT_REST), { gap: 0, jaw: 0, round: 0, dentalGap: 0, dentalJaw: 0, speaking: 1, expression: 1, latent: [0, 0, 0, 0, 0, 0] });
  assert.deepEqual(decodeMouthPose([0, 0, 0, 0, 0, 0]), { gap: 0, jaw: 0, round: 0, dentalGap: 0, dentalJaw: 0, speaking: 0, expression: 0, latent: [0, 0, 0, 0, 0, 0] });
});

test('a smile resting open is shut in pauses without a slit and comes back at the stop', async () => {
  // A toothy smile in every frame: speech pauses close it the way the original's rest
  // is closed, with the lips overlapping so no sub-pixel slit shows the video's teeth.
  const smile = { region: [100, 200, 280, 380], outer: loop(36, 12), inner: loop(31, 5) };
  const binding = new CharacterBinding({ ...await loadCharacter(), frames: [smile] });
  const rest = binding.restFrame(0);
  const silence = binding.update(0, LATENT_REST);
  assert.equal(silence.exposure, 0);
  assert.ok(silence.dental.sealed > 0.99, `sealed ${silence.dental.sealed}`);
  for (let i = 4; i < 37; i++) {
    const lower = 80 - i;
    const apart = rest.innerLocal[lower][1] + binding.innerShift[lower * 2 + 1]
      - rest.innerLocal[i][1] - binding.innerShift[i * 2 + 1];
    assert.ok(apart < 0, `point ${i}: lips ${apart} apart in a pause`);
  }
  const wide = binding.update(0, SOUNDS.ai);
  assert.ok(wide.exposure === 1 && wide.gap / wide.width > 0.12, `ai ${wide.gap / wide.width}`);
  // Shut and speaking, the grin's thread-thin corners round out instead of leaving a
  // thick middle between two points, which read as a duck bill.
  binding.update(0, SOUNDS.a);
  const corner = i => Math.abs(rest.innerLocal[i][1] + binding.innerShift[i * 2 + 1]
    - rest.outerLocal[i][1] - binding.outerShift[i * 2 + 1]) / rest.thickness[i];
  assert.ok(corner(4) > 1.1 && corner(76) > 1.1, `corners ${corner(4)} ${corner(76)}`);
  const stopped = binding.update(0, new Float32Array(12));
  assert.equal(stopped.neutral, true);
});

test('the middle of the upper lip rises as one piece, so its edge never scallops', async () => {
  // The fitted curve lifted the upper lip more a quarter of the way out than in the
  // middle; over an open mouth that drew its edge as an 'm', which the original lacks.
  const binding = new CharacterBinding(await rig());
  const rest = binding.restFrame(0);
  for (const name of ['i', 'a', 'ai']) {
    binding.update(0, SOUNDS[name]);
    const lift = i => binding.innerShift[i * 2 + 1];
    const middle = lift(20), quarter = (lift(15) + lift(25)) / 2;
    assert.ok(Math.abs(quarter - middle) < 0.006 * rest.width, `${name}: quarter ${quarter} vs middle ${middle}`);
  }
});

test('a clip that grins over bared teeth speaks from a neutral mouth, a shut smile does not', async () => {
  // Corners raised like a grin; open lips (teeth showing) in one clip, shut in the other.
  const ring = (a, b, lift) => Array.from({ length: 20 }, (_, i) => {
    const angle = i * Math.PI / 10, x = -Math.cos(angle) * a;
    return [90 + x, 85 - Math.sin(angle) * b - lift * (x / 36) ** 2];
  }).flat();
  const clip = innerHeight => Array.from({ length: 6 }, () => ({
    region: [100, 200, 280, 380], outer: ring(36, 12, 8), inner: ring(31, innerHeight, 8),
  }));
  const asset = await loadCharacter();
  const grinning = new CharacterBinding({ ...asset, frames: clip(5) });
  const smiling = new CharacterBinding({ ...asset, frames: clip(0.3) });
  assert.ok(grinning.clipGrin().weight > 0.99 && grinning.clipGrin().raise > 0.05, JSON.stringify(grinning.clipGrin()));
  assert.equal(smiling.clipGrin().weight, 0);
  const corners = binding => {
    const g = binding.update(0, SOUNDS.a);
    const at = v => [g.skin[v * 7], g.skin[v * 7 + 1]];
    return { left: at(0), right: at(40), g };
  };
  const grin = corners(grinning), rest = grinning.restFrame(0);
  const restLeft = { skin: grinning.update(0, new Float32Array(12)).skin.slice() };
  const shutLeft = [restLeft.skin[0], restLeft.skin[1]], shutRight = [restLeft.skin[280], restLeft.skin[281]];
  // Corners come in and down while talking.
  assert.ok(grin.right[0] - grin.left[0] < (shutRight[0] - shutLeft[0]) - 0.04 * rest.width, 'corners draw in');
  assert.ok(grin.left[1] > shutLeft[1] + 0.02 * rest.width, 'corners come down');
  // The skin moves with the lips: no triangle of the lip and its surrounding skin flips.
  const area = (p, a, b, c) => (p[b*7]-p[a*7])*(p[c*7+1]-p[a*7+1])-(p[c*7]-p[a*7])*(p[b*7+1]-p[a*7+1]);
  const still = grinning.update(0, LATENT_REST).skin.slice();
  const open = grinning.update(0, SOUNDS.a).skin.slice();
  let flipped = 0;
  for (let t = 0; t < asset.indices.length; t += 3) {
    const [a, b, c] = [asset.indices[t], asset.indices[t + 1], asset.indices[t + 2]];
    const before = area(still, a, b, c);
    if (Math.abs(before) > 2 && area(open, a, b, c) * Math.sign(before) < -2) flipped++;
  }
  assert.equal(flipped, 0, 'skin folds over at the corners');
  // The skin just outside each corner draws in with it rather than staying put, which
  // is what tore the corner open.
  const skinOutside = (skin, i) => skin[(2 * 80 + i) * 7];
  assert.ok(skinOutside(open, 0) - skinOutside(restLeft.skin, 0) > 0.04 * rest.width, 'left cheek follows');
  assert.ok(skinOutside(restLeft.skin, 40) - skinOutside(open, 40) > 0.04 * rest.width, 'right cheek follows');
  // Its opening is an almond: much taller in the middle than halfway to the corners.
  grinning.update(0, SOUNDS.a);
  const partingAt = i => rest.innerLocal[80 - i][1] + grinning.innerShift[(80 - i) * 2 + 1]
    - rest.innerLocal[i][1] - grinning.innerShift[i * 2 + 1];
  assert.ok(partingAt(28) < 0.85 * partingAt(20), `almond ${partingAt(28)} vs ${partingAt(20)}`);
  // A shut smile keeps its own mouth.
  const smile = corners(smiling), smileRest = smiling.update(0, new Float32Array(12));
  assert.ok(Math.abs((smile.right[0] - smile.left[0]) - (smileRest.skin[280] - smileRest.skin[0])) < 0.05 * smiling.restFrame(0).width);
});

test('zero controls preserve every source texture coordinate and outer boundary', async () => {
  const binding = new CharacterBinding(await rig());
  const geometry = binding.update(0, new Float32Array(12));
  assert.equal(geometry.neutral, true);
  for (let i = 0; i < geometry.skin.length; i += 7) {
    assert.ok(Math.abs(geometry.skin[i] - geometry.skin[i + 2] * 180) < 2e-5);
    assert.ok(Math.abs(geometry.skin[i + 1] - geometry.skin[i + 3] * 180) < 2e-5);
  }
});

test('each signed control changes the generated mesh, with finite fixed boundary', async () => {
  const a = await rig(), binding = new CharacterBinding(a);
  const silence = binding.update(0, LATENT_REST).skin.slice();
  // Offsets from the silence vector, large enough to clear the sealed lips.
  for (let dimension = 0; dimension < 6; dimension++) for (const sign of [-1, 1]) {
    const controls = Array.from(LATENT_REST); controls[0] += 4; controls[dimension] += sign * 2;
    const changed = binding.update(0, controls);
    assert.equal(changed.neutral, false);
    assert.ok(changed.skin.every(Number.isFinite));
    const open = Array.from(LATENT_REST); open[0] += 4;
    assert.notDeepEqual(changed.skin.slice(), binding.update(0, open).skin.slice(), `c${dimension} ${sign}`);
    binding.update(0, controls);
    assert.deepEqual(binding.buffer.slice(-80 * 7), silence.slice(-80 * 7));
  }
});

test('the lips meet at the corners however wide the mouth opens', async () => {
  // As in the original engine, the corner is shared by both lips; only the middle parts.
  const binding = new CharacterBinding(await rig());
  const part = controls => { const g = binding.update(0, controls); return i => g.skin[(80 - i) * 7 + 1] - g.skin[i * 7 + 1]; };
  const small = Array.from(LATENT_REST); small[0] += 3.5;
  const wide = Array.from(LATENT_REST); wide[0] += 8;
  for (const controls of [small, wide]) {
    const at = part(controls);
    assert.ok(at(1) < at(20) * 0.3, `corner ${at(1)} against middle ${at(20)}`);
  }
  assert.ok(part(wide)(20) > part(small)(20), 'a larger latent opens further');
});

test('rounded sounds visibly draw the corners in', async () => {
  // The earlier model narrowed the mouth by 3% on u, which nobody could see.
  const binding = new CharacterBinding(await rig());
  const rest = snapshot(binding, LATENT_REST).width;
  for (const name of ['u', 'y']) assert.ok(snapshot(binding, SOUNDS[name]).width < rest * 0.86, `${name} ${snapshot(binding, SOUNDS[name]).width / rest}`);
});

test('stopping never flashes the mouth open on the way from speech to the video', async () => {
  // Frames are blended between the last pose and the all-zero stop, so every blend must stay between them.
  const binding = new CharacterBinding(await rig());
  for (const from of [LATENT_REST, SOUNDS.bilabial, SOUNDS.a]) {
    const most = Math.max(binding.update(0, from).gap, binding.restFrame(0).originalGap);
    for (let k = 0; k <= 1; k += 0.1) assert.ok(binding.update(0, from.map(value => value * (1 - k))).gap <= most + 0.4, `blend ${k}`);
  }
});

test('labelled sounds keep their articulation order', async () => {
  const binding = new CharacterBinding(await rig());
  const pose = Object.fromEntries(Object.entries(SOUNDS).map(([name, c]) => [name, snapshot(binding, c)]));
  const rest = snapshot(binding, LATENT_REST);
  const gap = name => pose[name].gap - rest.gap;
  // Mouth opening: wide vowels, then spread sounds, then rounded, then closures.
  assert.ok(gap('ai') > gap('palatal') * 0.95 && gap('a') > gap('palatal'));
  assert.ok(gap('palatal') > gap('o') && gap('a') > gap('apical'));
  assert.ok(gap('o') > gap('u'));
  assert.ok(gap('f') < gap('o') && gap('u') > gap('bilabial'));
  assert.ok(pose.bilabial.g.exposure === 0, 'm, b, p reveal no interior');
  assert.ok(pose.a.g.exposure === 1 && pose.ai.g.exposure === 1);
  assert.ok(gap('a') / rest.g.width > 0.1 && gap('ai') / rest.g.width < 0.34, 'speech-sized, not gaping');
  // Mouth width: rounded sounds narrow it, spread sounds do not.
  assert.ok(pose.u.width < rest.width * 0.97);
  assert.ok(pose.o.width < pose.i.width);
  assert.ok(pose.y.width < pose.palatal.width);
  assert.ok(pose.palatal.width > rest.width);
});

test('opening moves the lower lip most and the upper lip a little, with both lips thinning', async () => {
  const binding = new CharacterBinding(await rig());
  const rest = snapshot(binding, LATENT_REST);
  const open = snapshot(binding, SOUNDS.a);
  const lowerDrop = open.lower[1] - rest.lower[1];
  const upperLift = rest.upper[1] - open.upper[1];
  assert.ok(lowerDrop > 0 && upperLift > 0);
  assert.ok(lowerDrop > upperLift * 1.2);
  const spread = snapshot(binding, SOUNDS.palatal);
  const spreadLift = rest.upper[1] - spread.upper[1];
  // As in the original, a spread sound lifts the upper lip a little; the lower lip still parts it.
  assert.ok(spreadLift > 0 && spreadLift < spread.lower[1] - rest.lower[1], 'spread sounds lift the upper lip a little');
  // A wide vowel stretches the lips vertically without scaling up the whole mouth.
  for (const pose of [open, snapshot(binding, WIDE)]) {
    const ratio = pose.width / rest.width;
    assert.ok(ratio > 0.97 && ratio < 1.03, `width relative to rest: ${ratio}`);
  }
});

test('the jaw carries the chin while the nose and the crop edge stay still', async () => {
  const binding = new CharacterBinding(await rig());
  const rest = binding.update(0, LATENT_REST).skin.slice();
  const open = binding.update(0, SOUNDS.ai).skin;
  const moved = (ring, index) => open[((ring + 1) * 80 + index) * 7 + 1] - rest[((ring + 1) * 80 + index) * 7 + 1];
  const chin = moved(2, 60);
  assert.ok(chin > 1, `chin should follow the jaw, moved ${chin}`);
  assert.ok(Math.abs(moved(2, 20)) < chin * 0.4, 'skin under the nose stays near rest');
  assert.equal(moved(4, 60), 0);
  assert.equal(moved(4, 20), 0);
});

test('the opening and the teeth centre on the mouth midline when the head is turned', async () => {
  // Corners stay put while the middle of the lips sits to one side, as on a turned face.
  const shifted = (rx, ry) => Array.from({ length: 20 }, (_, i) => {
    const angle = i * Math.PI / 10, x = -Math.cos(angle) * rx;
    return [90 + x + 4 * (1 - (x / rx) ** 2), 85 - Math.sin(angle) * ry];
  }).flat();
  const asset = { ...await loadCharacter(), frames: [{ region: [100, 200, 280, 380], outer: shifted(36, 8), inner: shifted(31, 0.7) }] };
  const g = new CharacterBinding(asset).update(0, SOUNDS.a);
  assert.ok(Math.abs(g.cavity[21 * 7 + 2]) < 0.03, `upper midline sits at ${g.cavity[21 * 7 + 2]}`);
  assert.ok(Math.abs(g.cavity[61 * 7 + 2]) < 0.03, `lower midline sits at ${g.cavity[61 * 7 + 2]}`);
});

test('a symmetric mouth stays symmetric for every sound, so nothing tilts', async () => {
  const binding = new CharacterBinding(await rig());
  for (const [name, controls] of Object.entries(SOUNDS)) {
    const g = binding.update(0, controls);
    for (let ring = 0; ring < 6; ring++) for (let i = 1; i < 40; i++) {
      const a = ring * 80 + i, b = ring * 80 + (40 - i);
      const ax = g.skin[a * 7], ay = g.skin[a * 7 + 1], bx = g.skin[b * 7], by = g.skin[b * 7 + 1];
      assert.ok(Math.abs((ax - 90) + (bx - 90)) < 0.2, `${name} x ring ${ring} seg ${i}`);
      assert.ok(Math.abs(ay - by) < 0.2, `${name} y ring ${ring} seg ${i}`);
    }
  }
});

test('no pose folds the mesh over itself', async () => {
  const asset = await rig(), binding = new CharacterBinding(asset);
  const area = (p, a, b, c) => (p[b * 7] - p[a * 7]) * (p[c * 7 + 1] - p[a * 7 + 1])
    - (p[c * 7] - p[a * 7]) * (p[b * 7 + 1] - p[a * 7 + 1]);
  const orientation = binding.update(0, LATENT_REST).skin.slice();
  const expected = [];
  for (let t = 0; t < asset.indices.length; t += 3)
    expected.push(Math.sign(area(orientation, asset.indices[t], asset.indices[t + 1], asset.indices[t + 2])));
  const poses = [...Object.values(SOUNDS)];
  // Our model's own range over 37 clips of people and synthetic voices, a little widened.
  for (const c0 of [-1.5, 3, 10]) for (const c1 of [-8, 0, 5]) for (const c2 of [-7.5, 0, 9.5])
    for (const c3 of [-9, 0, 5]) for (const c5 of [-12, 0, 5]) poses.push([c0, c1, c2, c3, 0, c5, 1]);
  for (const pose of poses) {
    const skin = binding.update(0, pose).skin;
    for (let t = 0, n = 0; t < asset.indices.length; t += 3, n++) {
      if (!expected[n]) continue;
      const value = area(skin, asset.indices[t], asset.indices[t + 1], asset.indices[t + 2]);
      // Thin slivers along the closed seam may flatten; a real flip has real area.
      assert.ok(value * expected[n] > -0.6, `fold ${JSON.stringify(pose)} triangle ${n}: ${value}`);
    }
  }
});

test('a smiling frame never folds the skin over its own opening', async () => {
  const smile = (lift, rx = 36, ry = 8) => {
    const ring = (a, b) => Array.from({ length: 20 }, (_, i) => {
      const angle = i * Math.PI / 10, x = -Math.cos(angle) * a;
      return [90 + x, 85 - Math.sin(angle) * b - lift * (x / rx) ** 2];
    }).flat();
    return { region: [100, 200, 280, 380], outer: ring(rx, ry), inner: ring(rx - 5, 0.7) };
  };
  const inside = (a, b, c, p) => {
    const side = (u, v) => (v[0] - u[0]) * (p[1] - u[1]) - (v[1] - u[1]) * (p[0] - u[0]);
    const signs = [side(a, b), side(b, c), side(c, a)];
    return signs.every(value => value > 0) || signs.every(value => value < 0);
  };
  // Corners rising past the top of the lip used to put the ray origin outside it.
  // Lift 11 bends as far as the most curved real frame measured (about -0.15).
  for (const lift of [0, 4, 8.1, 10, 11]) {
    const asset = { ...await loadCharacter(), frames: [smile(lift)] };
    // Opened wide: on a narrow opening the bent lip itself lies between its middle and its corners.
    const g = new CharacterBinding(asset).update(0, WIDE);
    const at = v => [g.skin[v * 7], g.skin[v * 7 + 1]];
    const hub = [g.cavity[0], g.cavity[1]], samples = [];
    for (let i = 1; i <= 80; i += 3) for (const reach of [0.3, 0.55, 0.8]) {
      samples.push([hub[0] + (g.cavity[i * 7] - hub[0]) * reach, hub[1] + (g.cavity[i * 7 + 1] - hub[1]) * reach]);
    }
    const covered = samples.filter(p => {
      for (let t = 0; t < asset.indices.length; t += 3)
        if (inside(at(asset.indices[t]), at(asset.indices[t + 1]), at(asset.indices[t + 2]), p)) return true;
      return false;
    }).length;
    assert.equal(g.exposure, 1);
    assert.ok(covered / samples.length < 0.03, `lift ${lift}: skin covers ${covered}/${samples.length}`);
  }
});

const smiling = (lift, lips = 8) => {
  const ring = (a, b) => Array.from({ length: 20 }, (_, i) => {
    const angle = i * Math.PI / 10, x = -Math.cos(angle) * a;
    return [90 + x, 85 - Math.sin(angle) * b - lift * (x / 36) ** 2];
  }).flat();
  return { region: [100, 200, 280, 380], outer: ring(36, lips), inner: ring(31, 0.7) };
};
/** [upper, lower] at the middle of the mouth, against the lips at rest. */
const lipThickness = (binding, sound, strength = 1) => {
  const rest = binding.restFrame(0);
  binding.update(0, sound.map((value, k) => k < 6 ? value * strength : value));
  return [20, 60].map(i => {
    const inner = rest.innerLocal[i][1] + binding.innerShift[i * 2 + 1];
    const outer = rest.outerLocal[i][1] + binding.outerShift[i * 2 + 1];
    return Math.abs(outer - inner) / rest.thickness[i];
  });
};

test('a vowel thins the lips, and the lower one goes on thinning as the mouth opens wide', async () => {
  for (const frame of [(await rig()).frames[0], smiling(8)]) {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: [frame] });
    const [closed, half, plain, wide] = [0, 0.5, 1, 2].map(strength => lipThickness(binding, SOUNDS.a, strength));
    for (const ratio of closed) assert.ok(Math.abs(ratio - 1) < 0.03, `closed ${ratio}`);
    assert.ok(half[0] < closed[0] - 0.1 && plain[0] < half[0] - 0.05, `upper ${half} to ${plain}`);
    assert.ok(plain[0] >= 0.59 && plain[0] <= 0.71, `upper ${plain[0]}`);
    // On an ordinary opening too: thinned only when wide, speech still read as thick lips.
    assert.ok(half[1] < closed[1] - 0.06 && plain[1] < half[1] - 0.05, `lower ${closed} to ${half} to ${plain}`);
    assert.ok(plain[1] >= 0.6 && plain[1] <= 0.72, `lower ${plain[1]}`);
    // The widest: a phone user saw a lower lip that stayed as thick as on a small opening.
    assert.ok(wide[0] >= 0.55 && wide[0] <= 0.71, `upper ${wide[0]}`);
    assert.ok(wide[1] >= 0.55 && wide[1] <= 0.66 && wide[1] < plain[1] - 0.02, `lower ${plain[1]} to ${wide[1]}`);
  }
});

test('an open mouth never has thicker lips, however rounded the sound', async () => {
  // Thickening on u once leaked into every half-open vowel, and speech read as swollen.
  const binding = new CharacterBinding(await rig());
  for (const name of ['a', 'ai', 'ao', 'o', 'e', 'u', 'y']) for (let strength = 0.6; strength <= 2; strength += 0.1) {
    const [upper, lower] = lipThickness(binding, SOUNDS[name], strength);
    const { gap, width } = binding.update(0, SOUNDS[name].map((value, k) => k < 6 ? value * strength : value));
    if (gap / width < 0.12) continue;
    assert.ok(upper < 0.85 && lower < 0.9, `${name} x${strength.toFixed(1)} opens ${(gap / width).toFixed(2)}: ${upper}, ${lower}`);
  }
});

test('a narrow opening never thickens the lips, rounded or not', async () => {
  for (const frame of [(await rig()).frames[0], smiling(8)]) {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: [frame] });
    const shut = lipThickness(binding, SOUNDS.a, 0);
    for (const name of ['a', 'i', 'o', 'u', 'y']) for (const strength of [0.2, 0.4, 0.6]) {
      const ratio = lipThickness(binding, SOUNDS[name], strength);
      for (const lip of [0, 1]) assert.ok(ratio[lip] <= shut[lip] + 0.05, `${name} x${strength}: ${ratio} from ${shut}`);
    }
  }
});

test('thinner lips do not press the mouth flat: its outline grows as it opens', async () => {
  // Full lips, as the person who read as flat has: thinning takes the most height from those.
  const binding = new CharacterBinding({ ...await loadCharacter(), frames: [smiling(0, 14)] }), rest = binding.restFrame(0);
  const height = strength => {
    binding.update(0, SOUNDS.a.map((value, k) => k < 6 ? value * strength : value));
    return (rest.outerLocal[60][1] + binding.outerShift[121] - rest.outerLocal[20][1] - binding.outerShift[41]) / rest.width;
  };
  const heights = [0, 0.25, 0.5, 0.75, 1, 1.5, 2].map(height);
  for (let i = 1; i < heights.length; i++)
    assert.ok(heights[i] > heights[i - 1] - 0.001, `the outline shrinks while opening: ${heights.map(h => h.toFixed(3))}`);
});

test('small partings stay shut and real closures seal, as in the original', async () => {
  // The original's lips overlap at rest, so a slight latent does not part them.
  const binding = new CharacterBinding(await rig());
  const nearly = Array.from(LATENT_REST); nearly[0] += 0.4;
  const between = binding.update(0, nearly);
  assert.ok(between.dental.opening < 0.03, `still shut: ${between.dental.opening}`);
  assert.equal(binding.update(0, SOUNDS.bilabial).exposure, 0);
});

test('silence never pries apart lips the video shows touching', async () => {
  const asset = await rig();
  // Measured lips can overlap slightly; where they meet must still be the video's.
  asset.frames[0].inner = loop(31, -0.3);
  const binding = new CharacterBinding(asset);
  const g = binding.update(0, LATENT_REST);
  const innerMotion = Math.max(...Array.from(binding.innerShift, Math.abs));
  assert.ok(innerMotion < 0.03, `inner lips moved ${innerMotion}`);
  assert.equal(g.exposure, 0);
});

test('combined closure keeps paired inner lips ordered without suppressing signed input', async () => {
  const binding = new CharacterBinding(await rig());
  const controls = [-25, -10, -5, 12, 0, 0];
  const geometry = binding.update(0, controls);
  assert.deepEqual(geometry.coefficients, controls);
  for (let i = 1; i < 40; i++) {
    assert.ok(geometry.skin[(80 - i) * 7 + 1] >= geometry.skin[i * 7 + 1]);
  }
});

test('a video resting with parted lips can still seal for a closure, right out to the corners', async () => {
  const asset = await rig();
  asset.frames[0].inner = loop(31, 5);
  const binding = new CharacterBinding(asset);
  // The stop sentinel shows the video as it is; the rest latent mid-speech already
  // closes such a mouth, as the original engine does between syllables.
  const rest = binding.update(0, [0, 0, 0, 0, 0, 0]);
  const restGap = rest.gap;
  const part = (g, i) => g.skin[(80 - i) * 7 + 1] - g.skin[i * 7 + 1];
  const restSide = part(rest, 8);
  const sealed = binding.update(0, [-10, -8, -12, 0, 0, 0]);
  assert.ok(sealed.gap < restGap * 0.25, `closed to ${sealed.gap} from ${restGap}`);
  assert.ok(part(sealed, 8) < restSide * 0.5, `side still ${part(sealed, 8)} of ${restSide}`);
  assert.equal(sealed.exposure, 0);
});

test('a mouth resting open eases back to the video after speech instead of popping', async () => {
  const asset = await rig();
  asset.frames[0].inner = loop(31, 5);
  const binding = new CharacterBinding(asset);
  const zero = new Float32Array(6);
  const restGap = binding.update(0, zero).gap;
  const dynamics = new MouthDynamics();
  dynamics.snap(decodeMouthPose(LATENT_REST));
  const shut = binding.update(0, LATENT_REST, { ...dynamics.pose }).gap;
  // One painted frame after the stop sentinel: part of the way back, not all of it.
  const after = binding.update(0, zero, { ...dynamics.step(decodeMouthPose(zero), 0.04) });
  assert.equal(after.neutral, false, 'still easing');
  assert.ok(shut < after.gap && after.gap < restGap, `shut ${shut}, one frame later ${after.gap}, rest ${restGap}`);
  for (let k = 0; k < 100; k++) dynamics.step(decodeMouthPose(zero), 0.04);
  assert.equal(binding.update(0, zero, { ...dynamics.pose }).neutral, true, 'settles on the video');
});

test('a video resting with parted lips reports its real aperture, so its teeth do not dim', async () => {
  const asset = await rig();
  asset.frames[0].inner = loop(31, 5);
  const binding = new CharacterBinding(asset);
  // Speech shuts such a mouth and opens it from there; what is reported is the
  // aperture itself, not the change from the video's rest.
  const g = binding.update(0, SOUNDS.ai);
  assert.ok(Math.abs(g.dental.opening - g.gap / g.width) < 1e-9, 'the real aperture');
  assert.ok(g.dental.opening > 0.08, `aperture ${g.dental.opening}`);
});

test('a lip that lifts high never bares more than the crowns of the upper teeth', async () => {
  const binding = new CharacterBinding(await rig());
  for (const [name, controls] of Object.entries({ ...SOUNDS, wide: WIDE })) {
    const { dental } = binding.update(0, controls);
    // Past this the picture of the teeth runs out into gum.
    assert.ok(dental.upperEdge - dental.upperLip <= 0.108, `${name} shows ${dental.upperEdge - dental.upperLip}`);
  }
});

test('the upper teeth stay put while the lips move over them syllable by syllable', async () => {
  const binding = new CharacterBinding(await rig());
  const dynamics = new MouthDynamics();
  const open = SOUNDS.a, closed = SOUNDS.bilabial;
  let lipRange = [Infinity, -Infinity], edgeRange = [Infinity, -Infinity];
  for (let n = 0; n < 240; n++) {
    // 5 Hz syllables like ma-ma-ma: the lips part and seal while the jaw crosses zero.
    const blend = 0.5 + 0.5 * Math.sin(n / 60 * 2 * Math.PI * 5);
    const latent = open.map((value, index) => closed[index] + (value - closed[index]) * blend);
    const { dental } = binding.update(0, latent, dynamics.step(decodeMouthPose(latent), 1 / 60));
    if (n < 60) continue;
    lipRange = [Math.min(lipRange[0], dental.upperLip), Math.max(lipRange[1], dental.upperLip)];
    edgeRange = [Math.min(edgeRange[0], dental.upperEdge), Math.max(edgeRange[1], dental.upperEdge)];
  }
  const lip = lipRange[1] - lipRange[0], edge = edgeRange[1] - edgeRange[0];
  assert.ok(lip > 0.03, `the sweep must really move the lip: ${lip}`);
  // Under 1.5 px on a mouth 50 px wide, too little to see as sliding.
  assert.ok(edge < 0.03, `edge moved ${edge} against the lip's ${lip}`);
});

test('the upper teeth do not pop as the jaw crosses zero', async () => {
  const binding = new CharacterBinding(await rig());
  const edgeAt = jaw => binding.update(0, SOUNDS.a, { gap: 0.2, jaw, round: 0 }).dental.upperEdge;
  for (let jaw = -0.04; jaw < 0.08; jaw += 0.005) {
    const step = Math.abs(edgeAt(jaw + 0.005) - edgeAt(jaw));
    assert.ok(step < 0.004, `edge stepped ${step} at jaw ${jaw}`);
  }
});

test('peak openings read clearly while small ones stay small', async () => {
  // What the average sound shows, in mouth widths.
  const binding = new CharacterBinding(await rig());
  const widthOf = controls => { const g = binding.update(0, controls); return g.gap / g.width; };
  assert.ok(widthOf(SOUNDS.ai) > 0.12, `ai ${widthOf(SOUNDS.ai)}`);
  assert.ok(widthOf(SOUNDS.a) > 0.11, `a ${widthOf(SOUNDS.a)}`);
  assert.ok(widthOf(WIDE) > 0.2, `wide ${widthOf(WIDE)}`);
  assert.ok(widthOf(SOUNDS.u) < widthOf(SOUNDS.a) * 0.5, `u ${widthOf(SOUNDS.u)}`);
});

test('extreme finite model output remains bounded and mouth gap stays positive', async () => {
  const binding = new CharacterBinding(await rig());
  for (const value of [-1e20, 1e20]) {
    const geometry = binding.update(0, new Float32Array(12).fill(value));
    assert.ok(geometry.gap >= 0.3);
    assert.ok(geometry.skin.every(Number.isFinite));
    for (let i = 0; i < geometry.skin.length; i += 7) {
      assert.ok(geometry.skin[i] >= -5 && geometry.skin[i] <= 185);
      assert.ok(geometry.skin[i + 1] >= -5 && geometry.skin[i + 1] <= 185);
    }
  }
});

test('bad frame geometry and nonfinite controls fail rather than falling back', async () => {
  const asset = await rig(), binding = new CharacterBinding(asset);
  assert.throws(() => binding.update(0, [NaN, 0, 0, 0, 0, 0]), /Invalid/);
  assert.throws(() => binding.update(-1, [0, 0, 0, 0, 0, 0]), /Invalid/);
  asset.frames[0].inner[0] = NaN;
  assert.throws(() => binding.update(0, [0, 0, 0, 0, 0, 0]), /geometry/);
});

test('collapsed contours and an interpolated zero support ray are rejected before GPU upload', async () => {
  for (const mutate of [
    f => f.outer.fill(90),
    // Between the middles of the two lips is where skin rays start.
    f => f.outer.splice(10, 2, f.outer[30], f.outer[31]),
  ]) {
    const asset = await rig();
    mutate(asset.frames[0]);
    const binding = new CharacterBinding(asset);
    assert.throws(() => binding.update(0, [1, 0, 0, 0, 0, 0]), /Invalid video-derived/);
  }
});

test('implementation does not load extracted rig binaries or template', async () => {
  const source = await readFile(new URL('../character-adapter.mjs', import.meta.url), 'utf8');
  assert.ok(!source.includes('fetch('));
  for (const name of ['face_mesh_vbo', 'texture_bs_', 'texture_teeth_180', 'face_template.json'])
    assert.ok(!source.includes(name));
});

function stubPlayer(FramePlayer, binding, video) {
  const player = Object.create(FramePlayer.prototype), draws = [], reads = [], cleanDraws = [];
  player.context = {
    save() {}, restore() {}, clearRect() {}, putImageData() {},
    // Drawn with a source rectangle, the video only patches its marked corner.
    drawImage(source, ...args) { if (source !== video || args.length === 4) draws.push(source); },
    getImageData(...args) { reads.push(args); },
  };
  player.canvas = { width: 720, height: 1280 };
  player.video = Object.assign(video, { videoWidth: 720, videoHeight: 1280 });
  player.readMarker = () => 0;
  player.skin = {};
  player.surface = {};
  player.clean = { width: 0, height: 0 };
  player.cleanContext = { drawImage(source, ...args) { cleanDraws.push(args); } };
  player.skinContext = { clearRect() {}, drawImage() {} };
  player.binding = binding;
  player.controls = new Float32Array(12);
  player.dynamics = new MouthDynamics();
  player.paints = [];
  player.renders = 0;
  player.renderer = { render() { player.renders++; } };
  return { player, draws, reads, cleanDraws };
}

test('FramePlayer neutral path leaves the source pixels untouched by the crop compositor', async () => {
  const { FramePlayer } = await import('../frame-player.mjs');
  const video = { readyState: 2, currentTime: 0 };
  const { player, draws, reads } = stubPlayer(FramePlayer, new CharacterBinding(await rig()), video);
  player.draw();
  assert.equal(player.renders, 0);
  assert.deepEqual(draws, [video]);
  assert.deepEqual(reads, [], 'the visible canvas is never read back');
  player.holdControls(SOUNDS.a);
  player.draw();
  assert.equal(player.renders, 1);
  assert.deepEqual(draws, [video, video, player.surface]);
});

test('FramePlayer converts each video frame once and skips a resting unchanged frame', async () => {
  const { FramePlayer } = await import('../frame-player.mjs');
  let frameCallback;
  const video = { readyState: 2, currentTime: 0, requestVideoFrameCallback(callback) { frameCallback = callback; return 1; } };
  const { player, draws, cleanDraws } = stubPlayer(FramePlayer, new CharacterBinding(await rig()), video);
  const videoDraws = () => draws.filter(source => source === video).length;
  player.draw(false);
  frameCallback(0, { presentedFrames: 1 });
  player.draw(false);
  assert.equal(videoDraws(), 2, 'the first known frame paints');
  player.draw(false);
  player.draw(false);
  assert.equal(draws.length, 2, 'the same frame with a resting mouth is not repainted');
  player.holdControls(SOUNDS.a);
  player.draw(false);
  player.draw(false);
  assert.equal(videoDraws(), 2, 'speech on the same frame does not convert the video again');
  assert.equal(draws.filter(source => source === player.clean).length, 2, 'it restores the clean mouth region');
  assert.equal(player.renders, 2);
  frameCallback(0, { presentedFrames: 2 });
  player.draw(false);
  assert.equal(videoDraws(), 3, 'a new video frame is converted once');
  assert.equal(cleanDraws.length, 3, 'and its clean mouth region kept');
  player.releaseControls();
  player.dynamics.snap();
  const before = draws.length;
  player.draw(false);
  assert.equal(draws.at(-1), player.clean, 'the first resting paint clears the old mouth');
  player.draw(false);
  assert.equal(draws.length, before + 1);
  player.draw();
  assert.equal(draws.at(-1), video, 'direct calls always repaint in full');
});

test('FramePlayer blends between coefficient steps and eases shut after a stop', async () => {
  const { FramePlayer } = await import('../frame-player.mjs');
  const player = Object.create(FramePlayer.prototype);
  player.controls = new Float32Array(12);
  player.dynamics = new MouthDynamics();
  player.running = true;
  const a = new Float32Array(12).fill(2), b = new Float32Array(12).fill(6);
  player.setControls(a, b, 0.25);
  assert.equal(player.controls[0], 3);
  player.setControls(a, null, 0.75);
  assert.equal(player.controls[0], 2, 'without a following step the current one holds');
  player.holdControls(SOUNDS.a);
  player.releaseControls();
  assert.ok(player.controls.every(value => value === 0));
  assert.ok(player.dynamics.pose.gap > 0, 'a painting player eases the mouth shut');
  player.holdControls(SOUNDS.a);
  player.running = false;
  player.releaseControls();
  assert.deepEqual(player.dynamics.pose, { gap: 0, jaw: 0, round: 0, dentalGap: 0, dentalJaw: 0, speaking: 0, expression: 0, latent: [0, 0, 0, 0, 0, 0] }, 'nothing will paint the easing');
});

test('the expression changes gently at both ends while the lips keep up with the sound', () => {
  const talking = decodeMouthPose(SOUNDS.a), silent = decodeMouthPose(new Float32Array(12));
  const run = (dynamics, target) => Array.from({ length: 60 }, () => ({ ...dynamics.step(target, 1 / 60) }));
  const dynamics = new MouthDynamics();
  for (const [poses, from, to] of [[run(dynamics, talking), 0, 1], [run(dynamics, silent), 1, 0]]) {
    const path = [from, ...poses.map(({ expression }) => expression)], steps = path.slice(1).map((v, i) => Math.abs(v - path[i]));
    assert.ok(steps[0] < 0.02, `sets off at ${steps[0]}`);
    assert.ok(Math.max(...steps) < 0.06, `quickest paint moves it ${Math.max(...steps)}`);
    assert.ok(steps.indexOf(Math.max(...steps)) > 3, 'it picks up speed rather than starting at its quickest');
    assert.ok(Math.abs(path.at(-1) - to) < 0.02, `after a second it is at ${path.at(-1)}`);
  }
  const closing = new MouthDynamics();
  closing.snap(talking);
  assert.ok(closing.step(silent, 0.04).gap > talking.gap * 0.5, 'a stop does not snap the mouth shut');
  assert.ok(closing.step(silent, 0.3).gap < talking.gap * 0.05, 'but it is shut within a third of a second');
  const opened = new MouthDynamics().step(talking, 0.1);
  assert.ok(opened.gap > talking.gap * 0.95, 'the lips are open long before the smile has gone');
});

test('mouth easing depends on elapsed time, not on how many paints it took', () => {
  const target = { gap: 0.2, jaw: 0.1, round: -0.3 };
  const once = new MouthDynamics(), split = new MouthDynamics();
  once.step(target, 0.04);
  for (let i = 0; i < 4; i++) split.step(target, 0.01);
  for (const key of Object.keys(target)) assert.ok(Math.abs(once.pose[key] - split.pose[key]) < 1e-9, key);
  assert.ok(once.pose.gap > 0 && once.pose.gap < target.gap);
  const closing = new MouthDynamics(), opening = new MouthDynamics();
  closing.snap({ gap: 0.2, jaw: 0, round: 0 });
  closing.step({ gap: 0, jaw: 0, round: 0 }, 0.02);
  opening.step({ gap: 0.2, jaw: 0, round: 0 }, 0.02);
  assert.ok(0.2 - closing.pose.gap < opening.pose.gap, 'closing does not outrun opening');
});

test('small signed motion converges continuously to the original video', async () => {
  const binding = new CharacterBinding(await rig());
  for (let dimension = 0; dimension < 6; dimension++) for (const sign of [-1, 1]) {
    const controls = new Float32Array(12); controls[dimension] = sign * 1e-7;
    const geometry = binding.update(0, controls);
    assert.equal(geometry.neutral, false);
    assert.ok(geometry.activity < 1e-4, `${dimension}: ${geometry.activity}`);
    assert.ok(geometry.exposure < 1e-10);
  }
  // Eased back to rest while the stop sentinel is held: exactly the source again.
  const settled = binding.update(0, new Float32Array(12), { gap: 1e-4, jaw: 1e-4, round: 1e-4 });
  assert.equal(settled.neutral, true);
  const easing = binding.update(0, new Float32Array(12), { gap: 0.05, jaw: 0.02, round: 0 });
  assert.equal(easing.neutral, false, 'still shutting after a stop');
});

test('tracking that starts on the wrong spot is repaired, while real head movement is kept', () => {
  const at = dy => {
    const f = frame();
    f.region = [100, 200 + dy, 280, 380 + dy];
    return f;
  };
  const video = Array.from({ length: 30 }, () => at(0));
  video[0] = at(40); video[1] = at(20);
  const repaired = repairTrackingJumps(video);
  assert.equal(repaired[0], video[2], 'first frame takes the next stable measurement');
  assert.notEqual(repaired[0], video[0]);
  assert.notEqual(repaired[1], video[1]);
  assert.equal(repaired[2], video[2]);
  assert.equal(video[0].region[1], 240, 'input is not modified');
  const moved = Array.from({ length: 30 }, (_, i) => at(i < 15 ? 0 : 60));
  assert.deepEqual(repairTrackingJumps(moved).map(f => f.region[1]), moved.map(f => f.region[1]));
  const brief = [at(0), at(0), at(40)];
  assert.deepEqual(repairTrackingJumps(brief), brief, 'too short to judge a loop');
  // A longer excursion is either repaired whole or left whole, never in part.
  for (const run of [1, 2, 3, 4, 5, 6, 7]) {
    const trip = Array.from({ length: 60 }, (_, i) => at(i >= 20 && i < 20 + run ? 60 : 0));
    const fixed = repairTrackingJumps(trip);
    const touched = trip.map((f, i) => (fixed[i] !== f ? i : -1)).filter(i => i >= 0);
    if (run <= 3) assert.equal(touched.length, run, `run ${run} replaced whole`);
    else assert.deepEqual(touched, [], `run ${run} left alone`);
  }
});

test('a smile-stretched mouth opens less than a neutral one of the same width', async () => {
  const apertureFor = async outerHeight => {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: [{ ...frame(), outer: loop(36, outerHeight) }] });
    const g = binding.update(0, SOUNDS.a);
    return g.gap / g.width;
  };
  const neutral = await apertureFor(12), smiling = await apertureFor(6);
  assert.ok(smiling < neutral * 0.85, `smiling ${smiling} vs neutral ${neutral}`);
  assert.ok(smiling > neutral * 0.5, 'the floor keeps a smiling mouth talking');
});

const FACE_POINTS = 468;
/** The test mouth on a face whose chin sits `lower` mouth widths below the nose base. */
const facedFrame = (lower, nose = 60) => {
  const face = Array.from({ length: FACE_POINTS }, () => [90, 60]).flat();
  const put = (id, x, y) => { face[id * 2] = x; face[id * 2 + 1] = y; };
  [172, 136, 150, 149, 176, 148, 152, 377, 400, 378, 379, 365, 397]
    .forEach((id, k) => put(id, 90 + (k - 6) * 8, 62 + lower * 72 - Math.abs(k - 6) * 3));
  [216, 206, 207, 205].forEach(id => put(id, 40, 80));
  [436, 426, 427, 425].forEach(id => put(id, 140, 80));
  put(2, 90, 62);
  put(129, 90 - nose / 2, 60);
  put(358, 90 + nose / 2, 60);
  return { ...frame(), eyeSpan: 125, face };
};

test('the jaw sizes the opening: a wide mouth on a long lower face is not mistaken for a smile', async () => {
  // Same mouth and same eyes, so only the length of the lower face tells them apart.
  const apertureFor = async (...lengths) => {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: lengths.map(facedFrame) });
    const g = binding.update(0, SOUNDS.a);
    return g.gap / g.width;
  };
  const short = await apertureFor(0.95), neutral = await apertureFor(1.14), long = await apertureFor(1.32);
  assert.ok(short < neutral * 0.95 && long > neutral * 1.08, `${short} ${neutral} ${long}`);
  // A nod shortens the face for a few frames; the size of the opening must not follow it.
  assert.equal(await apertureFor(0.8, 1.14, 1.14), neutral);
});

test('a shut smile relaxes to speak and comes back at the stop; a broad mouth at rest is left alone', async () => {
  // The same 72-unit mouth, corners raised, under a narrow nose (a smile) or a broad one (his build).
  const raised = nose => {
    const lift = points => points.map((value, k) => k % 2 ? value - 6 * ((points[k - 1] - 90) / 36) ** 2 : value);
    const rest = facedFrame(1.14, nose);
    return { ...rest, outer: lift(rest.outer), inner: lift(rest.inner) };
  };
  const cornersOf = async nose => {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: [raised(nose)] });
    const { left, right } = snapshot(binding, SOUNDS.a), rest = snapshot(binding, new Float32Array(12));
    return { dropped: left[1] - rest.left[1], narrowed: right[0] - left[0] - (rest.right[0] - rest.left[0]), rest };
  };
  const smiling = await cornersOf(50), broad = await cornersOf(60);
  assert.ok(smiling.dropped > broad.dropped + 2, `corners fall ${smiling.dropped} vs ${broad.dropped}`);
  assert.ok(smiling.narrowed < broad.narrowed - 4, `mouth narrows ${smiling.narrowed} vs ${broad.narrowed}`);
  assert.ok(smiling.rest.g.neutral, 'the stop shows the video\'s own smile');
});

test('a video already resting open is not opened a second time', async () => {
  // Measured over the whole opening: a grin's neutral mouth moves height from the
  // corners to the middle without opening any further.
  const apertureFor = async innerHeight => {
    const binding = new CharacterBinding({ ...await loadCharacter(), frames: [{ ...frame(), inner: loop(31, innerHeight) }] });
    const g = binding.update(0, SOUNDS.a), rest = binding.restFrame(0);
    let parting = 0;
    for (let i = 1; i < 40; i++)
      parting += Math.max(0, rest.innerLocal[80 - i][1] + binding.innerShift[(80 - i) * 2 + 1]
        - rest.innerLocal[i][1] - binding.innerShift[i * 2 + 1]);
    return parting / 39 / g.width;
  };
  const closed = await apertureFor(0.7), open = await apertureFor(4);
  assert.ok(open < closed * 1.1, `open rest ${open} vs closed rest ${closed}`);
});

test('tracking wobble is smoothed away while real movement is kept', () => {
  const still = Array.from({ length: 40 }, (_, i) => ({ ...frame(), inner: loop(31, 0.7 + (i % 2 ? 0.3 : -0.3)) }));
  const smoothed = smoothTracking(still);
  const wobble = frames => Math.max(...frames.slice(3, -3).map((f, i) => Math.abs(f.inner[11] - frames[i + 4].inner[11])));
  assert.ok(wobble(smoothed) < wobble(still) * 0.5, `${wobble(smoothed)} vs ${wobble(still)}`);
  const moved = Array.from({ length: 10 }, (_, i) => ({ ...frame(), region: i < 5 ? [100, 200, 280, 380] : [160, 200, 340, 380] }));
  const kept = smoothTracking(moved);
  assert.ok(kept[5].outer.every((v, i) => Math.abs(v - moved[5].outer[i]) < 1e-9), 'a jump of half a mouth width is motion, not wobble');
});

test('the lower teeth ride down with the jaw, leaving mouth interior between the rows', async () => {
  const binding = new CharacterBinding(await rig());
  const at = extra => { const c = Array.from(LATENT_REST); c[0] += extra; return binding.update(0, c).dental; };
  const small = at(3), large = at(7);
  assert.ok(large.lowerEdge - small.lowerEdge > 0.015, `lower teeth moved ${large.lowerEdge - small.lowerEdge}`);
  assert.ok(large.lowerEdge - large.upperEdge > 0.04, `rows only ${large.lowerEdge - large.upperEdge} apart`);
  const shut = binding.update(0, SOUNDS.bilabial).dental;
  assert.ok(shut.lowerEdge - shut.upperEdge < 0.03, 'closed lips keep the rows together');
});

test('the lower teeth stay with an open lower lip even when the jaw reads near zero', async () => {
  const binding = new CharacterBinding(await rig());
  // Speech hovers around zero jaw while the lower lip is already down; a jaw gate
  // used to pull the lower row back up to the seam there.
  for (const jaw of [0, 0.01, 0.02]) {
    const { dental } = binding.update(0, SOUNDS.a, { gap: 0.25, jaw, round: 0 });
    assert.ok(dental.lowerEdge > 0.02, `jaw ${jaw}: lower row held at ${dental.lowerEdge} with the lips apart`);
  }
});

test('a softly spoken vowel clears the overlap and reveals the mouth interior', async () => {
  const binding = new CharacterBinding(await rig());
  const quiet = SOUNDS.a.map((value, k) => k < 6 ? value * 0.2 : value);
  const g = binding.update(0, quiet);
  assert.ok(g.gap / g.width > 0.02 && g.exposure > 0.4, `gap ${g.gap / g.width}, exposure ${g.exposure}`);
});

test('upper teeth occupy at most 32 percent of the opening even with teeth turned up', async () => {
  const binding = new CharacterBinding(await rig());
  for (const teeth of [1, 1.8]) {
    binding.tuning = { ...binding.tuning, teeth };
    for (const sound of [...Object.values(SOUNDS), WIDE]) {
      const { dental } = binding.update(0, sound);
      const showing = dental.upperEdge - dental.upperLip;
      assert.ok(showing <= 0.32 * dental.opening + 1e-9, `${showing} of ${dental.opening}`);
    }
  }
});

test('upper teeth stop at the cap while more of the lower row shows on wide vowels', async () => {
  const binding = new CharacterBinding(await rig());
  const showing = controls => {
    const { dental } = binding.update(0, controls);
    return { upper: dental.upperEdge - dental.upperLip, lower: dental.opening - (dental.lowerEdge - dental.upperLip) };
  };
  assert.ok(showing(SOUNDS.bilabial).upper < 0.005, 'behind the lips on m, b, p');
  const [e, a, wide] = [SOUNDS.e, SOUNDS.a, WIDE].map(showing);
  assert.ok(e.upper > 0.01 && a.upper > e.upper && Math.abs(a.upper - 0.055) < 1e-6 && wide.upper === a.upper, `${e.upper} ${a.upper} ${wide.upper}`);
  assert.ok(wide.lower > a.lower && Math.abs(wide.lower - 0.06) < 1e-6, `lower ${wide.lower} vs upper ${wide.upper}`);
});

test('a smile does not come back between two words', async () => {
  const lift = points => points.map((value, k) => k % 2 ? value - 6 * ((points[k - 1] - 90) / 36) ** 2 : value);
  const rest = facedFrame(1.14, 50);
  const binding = new CharacterBinding({ ...await loadCharacter(), frames: [{ ...rest, outer: lift(rest.outer), inner: lift(rest.inner) }] });
  // Fully drawn in the pause too: faded out, the video's own smile showed through it.
  assert.equal(binding.update(0, LATENT_REST).activity, 1);
  assert.equal(binding.update(0, new Float32Array(12)).activity, 0);
});

test('teeth the video shows are used as they are and stay with the head while the lips move', async () => {
  const open = new CharacterBinding({ ...await loadCharacter(), frames: [{ ...frame(), inner: loop(31, 5) }] });
  assert.equal(new CharacterBinding(await rig()).update(0, SOUNDS.a).ownTeeth, null, 'a shut mouth has none to show');
  const placed = controls => Array.from(open.update(0, controls).ownTeeth);
  assert.deepEqual(placed(SOUNDS.a), placed(WIDE));
  const { ownTeeth, ownTeethShown } = open.update(0, WIDE);
  assert.equal(ownTeethShown, 1);
  // Each point reads the video exactly where it is drawn.
  for (let i = 0; i < ownTeeth.length; i += 7) {
    assert.ok(Math.abs(ownTeeth[i] / 180 - ownTeeth[i + 5]) < 1e-6 && Math.abs(ownTeeth[i + 1] / 180 - ownTeeth[i + 6]) < 1e-6);
  }
  assert.equal(open.update(0, new Float32Array(12)).ownTeeth, null, 'at the stop the video is shown untouched');
});

test('the crop handed to the renderer is whole pixels around the tracked one, inside the frame', async () => {
  const { FramePlayer } = await import('../frame-player.mjs');
  const player = Object.create(FramePlayer.prototype);
  player.canvas = { width: 720, height: 1280 };
  for (const region of [[100.3, 200.7, 280.3, 380.7], [0, 0, 90.5, 90.5], [600.2, 1160.4, 719.8, 1280], [10, 20, 110, 120]]) {
    const [left, top, side] = player.wholePixels(region);
    assert.ok([left, top, side].every(Number.isInteger));
    assert.ok(left <= region[0] && top <= region[1] && left + side >= region[2] && top + side >= region[3], `${region} in ${[left, top, side]}`);
    assert.ok(left >= 0 && top >= 0 && left + side <= 720 && top + side <= 1280);
  }
});


test('with the measured face, the chin outline drops evenly and the neck below takes it up', async () => {
  // A jaw line 25 units below the mouth centre and a nose base above it.
  const face = new Array(936).fill(90);
  const jaw = [172, 136, 150, 149, 176, 148, 152, 377, 400, 378, 379, 365, 397];
  jaw.forEach((id, k) => { face[id * 2] = 40 + k * 100 / 12; face[id * 2 + 1] = 110; });
  [2, 164, 167, 393, 97, 326, 98, 327].forEach((id, k) => { face[id * 2] = 76 + k * 4; face[id * 2 + 1] = 66; });
  const binding = new CharacterBinding({ ...await loadCharacter(), frames: [{ ...frame(), face }] });
  const rest = binding.restFrame(0), centre = rest.centre[1];
  const near = (lo, hi) => rest.rings.flat()
    .filter(({ source }) => Math.abs(source[0] - 90) <= 20 && source[1] > lo && source[1] < hi);
  const between = near(centre + 8, 100), outline = near(106, 114), neck = near(140, 180);
  assert.ok(between.length && outline.length && neck.length, 'the rings must reach lip, outline and neck');
  const middle = between.filter(({ source }) => Math.abs(source[0] - 90) < 4);
  assert.ok(Math.min(...middle.map(p => p.jaw)) > 0.5, 'the chin follows the jaw');
  // The jaw swings about its hinges, so the outline drops most at the chin and less
  // with every step sideways. A middle stretch dropping as one piece flattened the
  // chin's point and left a corner on each side of the jawline.
  const byDistance = outline.map(p => [Math.abs(p.source[0] - 90), p.jaw]).sort((a, b) => a[0] - b[0]);
  for (let k = 1; k < byDistance.length; k++)
    if (byDistance[k][0] > byDistance[k - 1][0] + 1)
      assert.ok(byDistance[k][1] < byDistance[k - 1][1], `outline shares ${JSON.stringify(byDistance)}`);
  assert.ok(byDistance[0][1] > 0.4 && byDistance.at(-1)[1] > 0.2, `outline shares ${JSON.stringify(byDistance)}`);
  // Moved skin is redrawn, never a blend of moved and still pixels (a double outline).
  assert.ok(outline.every(p => p.changed > 0.95), 'the outline is fully redrawn');
  assert.ok(Math.max(...neck.map(p => p.jaw)) < 0.05, `neck ${Math.max(...neck.map(p => p.jaw))}`);
});

test('嘴型權重先收嘴，遮擋時停畫，舊資料與滿權重相同', async () => {
  const asset = await rig();
  const render = mouthWeight => new CharacterBinding({
    ...asset, frames: [{ ...frame(), mouthWeight }],
  }).update(0, WIDE);
  const full = render(undefined);
  assert.deepEqual(render(1), full);
  assert.equal(render(0).neutral, true);
  assert.ok(render(0.5).gap < full.gap);
  assert.ok(render(0.5).gap > render(0).gap);
  // The lip itself drops as the mouth closes. Measure how much tooth remains below it.
  const showing = ({ dental }) => dental.upperEdge - dental.upperLip;
  assert.ok(showing(render(0.5)) < showing(full));
  for (const invalid of [-1, 2, NaN, null]) assert.throws(() => render(invalid));
});

test('只有畫面佐證的快速往返能通過跳點修補', () => {
  for (const length of [1, 2, 3]) {
    const trip = Array.from({ length: 16 }, (_, i) => {
      const dy = i >= 6 && i < 6 + length ? 40 : 0;
      return { ...frame(), region: [100, 200 + dy, 280, 380 + dy], face: Array(936).fill(90) };
    });
    trip[6].motionFromPrevious = trip[6 + length].motionFromPrevious = true;
    assert.deepEqual(repairTrackingJumps(trip), trip);
    delete trip[6].motionFromPrevious;
    delete trip[6 + length].motionFromPrevious;
    const start = [...trip.slice(6), ...trip.slice(0, 6)];
    assert.equal(repairTrackingJumps(start)[0], start[length]);
  }
});

test('短距離快速往返不被鄰格拉回', () => {
  const trip = Array.from({ length: 14 }, () => frame());
  trip[6].region = trip[7].region = [112, 200, 292, 380];
  const smoothed = smoothTracking(trip);
  for (const i of [5, 6, 7, 8]) assert.ok(Math.abs(smoothed[i].outer[0] - trip[i].outer[0]) < 1e-8);
});

const withVideoFrame = (t, timestamps) => {
  const previous = globalThis.VideoFrame;
  globalThis.VideoFrame = class { timestamp = timestamps.length > 1 ? timestamps.shift() : timestamps[0]; close() {} };
  t.after(() => { if (previous) globalThis.VideoFrame = previous; else delete globalThis.VideoFrame; });
};

test('嘴型跟著畫進畫布的那一格，不是較早回報的那一格', async t => {
  const { FramePlayer } = await import('../frame-player.mjs');
  withVideoFrame(t, [18 * 40000]);
  const video = { readyState: 2, currentTime: 0.72 };
  const { player, draws } = stubPlayer(FramePlayer, new CharacterBinding(await rig()), video);
  player.mediaTime = 17 / 25;
  player.draw(false);
  assert.equal(player.videoFrame, 18);
  assert.equal(draws.length, 1, '沒有換格就只畫一次');
});

test('畫到一半影片換格就重畫', async t => {
  const { FramePlayer } = await import('../frame-player.mjs');
  withVideoFrame(t, [17 * 40000, 18 * 40000]);
  const { player, draws } = stubPlayer(FramePlayer, new CharacterBinding(await rig()), { readyState: 2, currentTime: 0.72 });
  player.mediaTime = 17 / 25;
  player.draw(false);
  assert.equal(player.videoFrame, 18);
  assert.equal(draws.length, 2);
});

test('影格時間一律是 0 的瀏覽器，嘴型仍跟著影片走', async t => {
  const { FramePlayer } = await import('../frame-player.mjs');
  withVideoFrame(t, [0]);
  const { player } = stubPlayer(FramePlayer, new CharacterBinding(await rig()), { readyState: 2, currentTime: 0.69 });
  player.mediaTime = 17 / 25;
  player.draw(false);
  assert.equal(player.videoFrame, 17);
});

test('修跳點借了鄰格的形狀，收嘴的權重仍是影片當格的', () => {
  const clip = Array.from({ length: 16 }, () => ({ ...frame(), region: [100, 200, 280, 380] }));
  Object.assign(clip[0], { region: [100, 300, 280, 480], mouthWeight: 0.4 });
  clip[1].mouthWeight = 1;
  const track = prepareTrack(clip);
  assert.equal(track[0].region[1], 200, '第一格的位置借自後面');
  assert.equal(track[0].mouthWeight, 0.4);
  assert.ok(!('mouthWeight' in track[2]), '沒有權重的格不會多出權重');
});
