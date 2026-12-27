/**
 * Project-authored mouth rig. Geometry comes only from the person's video lip
 * landmarks; topology, masks, displacement fields and dental shading are generated
 * here. No extracted runtime mesh, template, morph table or atlas is read.
 */
import { DEFAULT_TUNING } from './tuning.mjs';

const SIZE = 180;
const SEGMENTS = 80;
const HALF = SEGMENTS / 2;
const SUPPORT = [0, 0.16, 0.38, 0.66, 1];
const clamp = (value, low, high) => Math.max(low, Math.min(high, value));
const smooth = (value) => {
  const t = clamp(value, 0, 1);
  return t * t * (3 - 2 * t);
};
const soft = (value, limit) => limit * Math.tanh(value / limit);
// log1p keeps precision where the sealed mouth must be indistinguishable from zero.
const softPositive = (value, knee) => {
  const x = value / knee;
  return knee * (x > 30 ? x : Math.log1p(Math.exp(x)));
};

// What the mouth model sends while it is speaking with the lips shut: six zero controls and
// the speaking flag. All zeros is the controller's stop: the video's own mouth, untouched.
export const LATENT_REST = Object.freeze([0, 0, 0, 0, 0, 0, 1]);
const SPEAKING = 6;
// Lips stay sealed until the decoded gap clears this margin, which is why a mouth
// can stay shut while the other channels keep moving around rest.
const SEAL_MARGIN = 0.03;
const SEAL_KNEE = 0.006;
const ROUND_GAIN = 2;
const MAX_GAP = 0.26;
const MAX_CLOSURE = 0.07;
const MAX_JAW = 0.26;
// A closed mouth's measured seam is a few hundredths of its width; above this the
// source video is showing an open mouth.
const REST_SEAM = 0.03;
// The narrowest a mouth is drawn, in rig units: what is left between lips that touch.
const SHUT_GAP = 0.3;
// Openings are sized in mouth widths, but it is the jaw that opens a mouth, so they are
// rescaled to how long this person's lower face is: nose base to chin, in mouth widths,
// against the face the lip table was judged on. Judged by the eyes alone, a man with a wide
// mouth and a long jaw read as smiling and opened a quarter less; of eight face proportions
// this one follows the original engine's openings best over 24 characters. Data without face
// points falls back to the eye span, and older data still to lip thickness (a smile thins it).
const LOWER_FACE = 1.14;
const MOUTH_TO_EYES = 0.47;
const NEUTRAL_THICKNESS = 0.14;
const OPENING_SCALE = [0.55, 1.15];
const LOWER_FACE_SCALE = [0.7, 1.2];
// People talking show their upper teeth, hung from the skull just under the lip, and of the lower
// ones little more than the edge. (Drawn the other way round, as the original engine has it, a
// smiling face looked wrong with nothing under its upper lip.) In mouth widths: how far the upper
// row comes down, and the decoded openings between which it does.
const UPPER_TEETH_SHOWING = 0.085;
const UPPER_TEETH_FROM = [0.02, 0.13];
// The lower row's share of the opening, from narrow to wide, and its limits.
const LOWER_TEETH_SHOWING = [0.008, 0.045];
const LOWER_TEETH_SHARE = [0.4, 0.2];
// Six controls and what each does to the lips, per unit, in mouth widths: the six directions
// that explain most (98%) of the lip movement tracked in our own talking videos, found by
// principal components over four speakers. Each line is a curve symmetric across the mouth,
// with s from -1 at one corner to 1 at the other: [y0, y2, y4, x1, x3] for
// y = y0 + y2·s² + y4·s⁴ (down positive) and x = x1·s + x3·s³.
export const LATENT_REACH = 32;
const CORNER_REACH = 0.05;
const CORNER_TAPER = 0.8;
const SEAL_OUTER_FOLLOW = 1;
// Kept small mid-lip: the vivid part of a lip is its inner half, so cropping deep
// there left shut lips the pale colour of their outer edge.
const SEAL_CROP = 0.1;
const SEAL_CORNER_CROP = 0.55;
const SEAL_OVERLAP = 0.6;
const SEAL_UPPER_SHARE = 0.35;
const SEAL_RELEASE = 0.06;
const JAW_TAPER_START = -0.3;
const SEAL_STRETCH_KEPT = 0;
const GRIN_ROUNDING = 0.5;
// The neutral mouth a grin speaks from: how far it draws in, as a share of the width,
// and how much of its corners' raise it takes back.
const NEUTRAL_NARROW = 0.12;
const NEUTRAL_LOWER = 0.8;
// Full within this many mouth widths of the middle, gone by the second: reaching the
// face's edge it dragged the jawline against the hair.
const NEUTRAL_REACH = [0.65, 1.15];
// How much of its parting a grin's neutral mouth moves from the corners to the middle.
const GRIN_ALMOND = 0.5;
// A shut smile speaks from the neutral mouth too, as the original's does: opened with its
// corners still up and wide, it became a crescent. How much it smiles is its width against
// the nose's, which a smile leaves nearly alone: 1.19 to 1.26 on faces at rest, whatever
// their build, and 1.39 to 1.44 on smiling ones (24 characters).
const SMILE_WIDTH = [1.26, 1.4];
// How much of the corner hold and corner pinch a grin's neutral mouth lets go of.
const GRIN_CORNER_LOOSEN = 0.6;
const LIP_THICKNESS_KEPT = [0.85, 1.15];
const CORNER_HOLD = 0.6;
// Measured on the original: its openings at the middle are this much (mouth widths)
// smaller than the lip field alone gives; the lower lip makes it up, as the upper
// lip's edge sits where the field puts it.
const LIP_OVERLAP = 0.02;
// The upper lip moves as one piece across its middle; the fitted curve bends it only
// from the first of these (in s) outwards and applies in full from the second, so the
// corners move as fitted. Bent across the whole lip, the curve lifted the lip more
// beside the middle than at it (1.8 to 3.6 hundredths of the mouth width on a, ai), which
// hung the middle down as an 'm' over the opening; measured on screen, the original
// adds no such sag to the video's own lip line.
const UPPER_LIP_BEND = [0.4, 0.8];
export const LIP_FIELD = Object.freeze({
  upper: [[-0.00525, 0.00127, 0.00425, 0.00904, -0.00311], [-0.00119, -0.00013, 0.00124, 0.00839, 0.00025],
    [-0.00388, 0.0035, 0.00071, -0.00526, -0.00056], [-0.00407, 0.00442, -0.0002, 0.00037, 0.00035],
    [-0.00029, -0.0001, 0.00041, 0.00032, -0.00001], [-0.00068, 0.00037, 0.00054, 0.00032, 0.00093]],
  lower: [[0.01788, -0.01691, -0.00124, 0.00739, -0.00189], [-0.00035, 0.00448, -0.00404, 0.00736, 0.00128],
    [0.00284, -0.00395, 0.00079, -0.0052, -0.00063], [-0.00175, 0.00064, 0.00096, 0.00046, 0.00029],
    [0.00074, 0.00083, -0.00159, -0.00051, 0.00082], [-0.0006, -0.00301, 0.00338, 0.00068, 0.00065]],
  outerUpper: [[-0.00255, -0.00221, 0.00464, 0.01077, -0.00358], [0.00112, -0.0023, 0.00122, 0.00444, 0.00374],
    [-0.00145, 0.00031, 0.00118, -0.00333, -0.00229], [-0.0036, 0.00309, 0.00079, 0.0013, -0.00022],
    [0.00005, 0.00006, 0.00007, -0.00182, 0.00167], [0.00164, -0.00185, 0.0002, -0.00103, 0.00216]],
  outerLower: [[0.01871, -0.01159, -0.00713, 0.01146, -0.00488], [-0.00329, 0.00882, -0.00524, 0.00016, 0.00804],
    [-0.00004, 0.00181, -0.00201, -0.00318, -0.00265], [-0.00097, 0.00136, -0.00028, 0.00092, 0.00004],
    [0.00142, 0.00242, -0.00375, -0.003, 0.00283], [-0.00037, -0.0016, 0.0016, -0.00016, 0.00137]],
});
// The channels that pose teeth, jaw and seal are read off the same table: how far each
// control parts the lips, drops the chin and draws the corners in.
const DECODE = Object.freeze({
  open: LIP_FIELD.lower.map((row, k) => row[0] - LIP_FIELD.upper[k][0]),
  jaw: LIP_FIELD.outerLower.map(row => row[0] * 0.5),
  round: LIP_FIELD.outerUpper.map((row, k) => -4 * (row[3] + row[4] + LIP_FIELD.outerLower[k][3] + LIP_FIELD.outerLower[k][4])),
});
const GAP_SHARE = 0.8;
// People rated the model's own openings a little small. Only a mouth already open is opened
// further (`opening` in tuning.mjs, 1.3): scaling everything also parted the lips on m, b and p.
export const OPENING_GAIN_FROM = Object.freeze([0.02, 0.07]);

/** Signed anatomy for one latent vector, in mouth widths (round is -1..1 after gain). */
export function decodeMouthPose(coefficients, { opening } = DEFAULT_TUNING) {
  const channel = (gains, latent) => gains.reduce((sum, gain, k) => sum + gain * latent[k], 0);
  // speaking: 1 in speech, 0 at the all-zero stop sentinel; eased like the rest.
  const speaking = smooth(coefficients[SPEAKING] ?? 0);
  const raw = Array.from({ length: 6 }, (_, k) => coefficients[k]);
  const [from, to] = OPENING_GAIN_FROM;
  const gain = 1 + (opening - 1) * smooth((channel(DECODE.open, raw) - from) / (to - from));
  const latent = raw.map(value => value * gain);
  const gap = GAP_SHARE * channel(DECODE.open, latent), jaw = channel(DECODE.jaw, latent);
  return { gap, jaw, round: channel(DECODE.round, latent), dentalGap: gap, dentalJaw: jaw, speaking, expression: speaking, latent };
}

// The jaw and rounding carry more mass than the lips. Closing is deliberately no
// quicker than opening: a one-step dip must not slam the mouth shut. The upper teeth
// are fixed to the skull, so they answer only to the phrase-level opening and stay
// put while the lips move over them syllable by syllable.
const FOLLOW_SECONDS = { open: 0.026, close: 0.03, jaw: 0.034, round: 0.04, dental: 0.14, speaking: 0.1, lips: 0.03 };
// Going from the video's own expression to a speaking face and back: a smile let go, lips made
// thicker. Eased twice over, so it sets off gently and settles in about half a second. With the
// speaking flag's own easing a smile dropped in 0.15 s, quickest at its first instant, and read
// as a jump. The lips themselves still open and shut with the sound.
const EXPRESSION_SECONDS = 0.14;
// Once the speech has stopped there is no sound left to keep up with, so the lips close this
// many times slower than they do between syllables; at that speed a stop snapped shut.
const RELEASE_SLOWER = 2.5;
const REST_POSE = Object.freeze({
  gap: 0, jaw: 0, round: 0, dentalGap: 0, dentalJaw: 0, speaking: 0, expression: 0, latent: Object.freeze([0, 0, 0, 0, 0, 0]),
});

/** Time-based easing of the pose, independent of how often frames are painted. */
export class MouthDynamics {
  constructor() { this.pose = { ...REST_POSE, latent: [...REST_POSE.latent] }; }

  snap(pose = REST_POSE) {
    this.pose = { ...pose, latent: [...(pose.latent ?? REST_POSE.latent)] };
    this.towards = this.pose.expression ?? 0;
    return this.pose;
  }

  step(target, seconds) {
    const lips = target.speaking > 0 ? seconds : seconds / RELEASE_SLOWER;
    const follow = (key, tau, elapsed = lips) => {
      this.pose[key] += (target[key] - this.pose[key]) * (1 - Math.exp(-elapsed / tau));
    };
    follow('gap', target.gap > this.pose.gap ? FOLLOW_SECONDS.open : FOLLOW_SECONDS.close);
    follow('jaw', FOLLOW_SECONDS.jaw);
    follow('round', FOLLOW_SECONDS.round);
    follow('dentalGap', FOLLOW_SECONDS.dental, seconds);
    follow('dentalJaw', FOLLOW_SECONDS.dental, seconds);
    follow('speaking', FOLLOW_SECONDS.speaking, seconds);
    // Both stages solved over the whole step, so a slow page eases as a fast one does.
    const goalNow = target.expression ?? 0, stage = seconds / EXPRESSION_SECONDS, kept = Math.exp(-stage);
    const behind = goalNow - (this.towards ?? 0);
    this.pose.expression = goalNow - ((goalNow - (this.pose.expression ?? 0)) + behind * stage) * kept;
    this.towards = goalNow - behind * kept;
    const ease = 1 - Math.exp(-lips / FOLLOW_SECONDS.lips);
    const latent = this.pose.latent ??= [0, 0, 0, 0, 0, 0];
    const goal = target.latent ?? REST_POSE.latent;
    for (let k = 0; k < 6; k++) latent[k] += (goal[k] - latent[k]) * ease;
    return this.pose;
  }
}

/**
 * The teeth, drawn once per character load. RG hold the upper row as a picture: shade and cover,
 * across the mouth and down the last TEETH_DEPTH of the crowns to just past their edges. BA hold
 * the lower row's shade and edge, which only vary across. Mirrored about the midline.
 */
export const TEETH_DEPTH = 0.12;
export const EDGE_ROOM = 0.012;
// Upper crowns from the middle out: where each ends (half mouth widths), and how much shorter
// than the front pair it is (mouth widths). The canine comes down again, as canines do.
const UPPER_CROWNS = [[0.32, 0], [0.55, 0.011], [0.74, 0.004], [0.88, 0.015], [1, 0.024]];
const LOWER_CROWNS = [0, 0.17, 0.36, 0.58, 0.78, 1];
export function createDentalProfile(width = 512, height = 64) {
  const pixels = new Uint8Array(width * height * 4);
  const place = (bounds, side) => {
    const index = Math.max(1, bounds.findIndex(bound => side <= bound));
    const lateral = Math.abs((side - bounds[index - 1]) / (bounds[index] - bounds[index - 1]) - 0.5) * 2;
    // Real crowns are not all one shade, which is part of what reads as tiles.
    return { index, lateral, own: 0.965 + 0.035 * Math.sin(index * 2.4) };
  };
  const upper = [0, ...UPPER_CROWNS.map(([end]) => end)];
  for (let x = 0; x < width; x++) {
    const side = Math.abs((x + 0.5) / width * 2 - 1);
    const above = place(upper, side), below = place(LOWER_CROWNS, side);
    // Biting edges are nearly straight in the middle and round off into the gap beside them.
    const edge = UPPER_CROWNS[above.index - 1][1] + 0.016 * above.lateral ** 5;
    const lowerBody = below.own * (1 - 0.25 * smooth((below.lateral - 0.82) / 0.18));
    for (let y = 0; y < height; y++) {
      const depth = (y + 0.5) / height * TEETH_DEPTH - EDGE_ROOM - edge;
      // Rounded across, a little darker at the root and where the edge turns translucent; the
      // gap is a soft shadow that opens towards the edge, never a ruled line.
      const across = 1 - 0.2 * above.lateral ** 3;
      const down = (1 - 0.16 * smooth((depth - 0.045) / 0.06)) * (0.9 + 0.1 * smooth(depth / 0.012));
      const gap = 1 - (0.42 - 0.2 * smooth(depth / 0.05)) * smooth((above.lateral - 0.86) / 0.14);
      pixels.set([above.own * across * down * gap, smooth(depth / 0.007 + 0.5), lowerBody, 1 - below.lateral ** 3]
        .map(value => Math.round(255 * clamp(value, 0, 1))), (y * width + x) * 4);
    }
  }
  return pixels;
}

function indices() {
  const result = [];
  // Ring zero is the inner lip, ring one the outer lip; five further rings
  // carry the deformation smoothly into an unchanged rectangular boundary.
  const rings = SUPPORT.length + 1;
  for (let ring = 0; ring < rings - 1; ring++) for (let i = 0; i < SEGMENTS; i++) {
    const next = (i + 1) % SEGMENTS;
    const a = ring * SEGMENTS + i, b = ring * SEGMENTS + next;
    const c = (ring + 1) * SEGMENTS + i, d = (ring + 1) * SEGMENTS + next;
    result.push(a, c, b, b, c, d);
  }
  return new Uint32Array(result);
}

export async function loadCharacter(_base, { signal } = {}) {
  if (signal?.aborted) throw new DOMException('cancelled', 'AbortError');
  return {
    profile: 'openvman.procedural-mouth.v1',
    size: SIZE,
    segments: SEGMENTS,
    count: (SUPPORT.length + 1) * SEGMENTS,
    indices: indices(),
    teeth: createDentalProfile(),
    atlasSize: [512, 64],
  };
}

function curve(points, index) {
  const n = points.length / 2, floor = Math.floor(index), t = index - floor;
  const p = (offset, axis) => points[((floor + offset + n) % n) * 2 + axis];
  return [0, 1].map(axis => 0.5 * (
    2 * p(0, axis) + (-p(-1, axis) + p(1, axis)) * t
    + (2 * p(-1, axis) - 5 * p(0, axis) + 4 * p(1, axis) - p(2, axis)) * t * t
    + (-p(-1, axis) + 3 * p(0, axis) - 3 * p(1, axis) + p(2, axis)) * t * t * t
  ));
}

// Skin rays must start inside the outer lip. The midpoint between the mouth corners
// does not: on a smile it sits above the upper lip, which folds the skin mesh down
// over the opening. Halfway between the middle of each lip is inside on real faces.
const rayOrigin = outer => [(outer[10] + outer[30]) / 2, (outer[11] + outer[31]) / 2];
const MINIMUM_RAY = 0.25;

export function validateLipFrame(frame) {
  if (!frame || !Array.isArray(frame.region) || frame.region.length !== 4
    || frame.region.some(value => !Number.isFinite(value))
    || frame.region[2] <= frame.region[0] || frame.region[3] <= frame.region[1]
    || !['outer', 'inner'].every(name => Array.isArray(frame[name])
      && frame[name].length === 40 && frame[name].every(value =>
        Number.isFinite(value) && value >= 0 && value <= SIZE))) {
    throw new Error('Invalid video-derived lip geometry');
  }
  for (const name of ['inner', 'outer']) {
    const p = frame[name];
    const width = Math.hypot(p[20] - p[0], p[21] - p[1]);
    if (width < 1 || width > SIZE) throw new Error('Invalid video-derived lip width');
  }
  if (frame.mouthWeight !== undefined && !(Number.isFinite(frame.mouthWeight)
    && frame.mouthWeight >= 0 && frame.mouthWeight <= 1))
    throw new Error('Invalid mouth weight');
  if (frame.eyeSpan !== undefined && !(Number.isFinite(frame.eyeSpan) && frame.eyeSpan >= 1 && frame.eyeSpan <= 4 * SIZE))
    throw new Error('Invalid video-derived eye span');
  if (frame.face !== undefined && !(Array.isArray(frame.face) && frame.face.length === FACE.values
    && frame.face.every(value => Number.isFinite(value) && value >= -3 * SIZE && value <= 4 * SIZE)))
    throw new Error('Invalid video-derived face points');
  const origin = rayOrigin(frame.outer);
  for (let i = 0; i < SEGMENTS; i++) {
    const point = curve(frame.outer, i / 4);
    if (Math.hypot(point[0] - origin[0], point[1] - origin[1]) < MINIMUM_RAY)
      throw new Error('Invalid video-derived lip support ray');
  }
  return frame;
}

/**
 * Replace frames the landmark tracker had not yet converged on. It can start a
 * video on the chin for a frame or two; pasting a mouth there would pop on every
 * loop. Only a whole excursion of at most maximumRun frames is replaced, and only if
 * the mouth is back where it was afterwards, counting the video as a loop. Anything
 * longer is real head movement and left alone. Returns a new array.
 */
export function repairTrackingJumps(frames, maximumRun = 3) {
  const count = frames.length;
  const repaired = frames.slice();
  if (count <= 2 * (maximumRun + 1)) return repaired;
  const places = frames.map(frame => {
    const scale = (frame.region[2] - frame.region[0]) / SIZE;
    return [frame.region[0] + (frame.outer[0] + frame.outer[20]) / 2 * scale,
      frame.region[1] + (frame.outer[1] + frame.outer[21]) / 2 * scale,
      Math.hypot(frame.outer[20] - frame.outer[0], frame.outer[21] - frame.outer[1]) * scale];
  });
  const apart = (a, b) => Math.hypot(places[a][0] - places[b][0], places[a][1] - places[b][1])
    > 0.25 * Math.min(places[a][2], places[b][2]);
  const wrap = index => (index + count) % count;
  // Split the loop into stretches of frames that stay together.
  const starts = [];
  for (let index = 0; index < count; index++) if (apart(wrap(index - 1), index)) starts.push(index);
  if (starts.length < 2) return repaired;
  const stretches = starts.map((start, n) => ({
    start, length: wrap((starts[n + 1] ?? starts[0]) - start) || count,
  }));
  stretches.forEach((stretch, n) => {
    if (stretch.length <= maximumRun) return;
    // Walk the short stretches that follow this stable one up to the next stable one.
    let run = 0, next = n;
    do { next = (next + 1) % stretches.length; run += stretches[next].length; }
    while (stretches[next].length <= maximumRun);
    run -= stretches[next].length;
    if (!run || run > maximumRun) return;
    const before = wrap(stretch.start + stretch.length - 1), after = stretches[next].start;
    if (apart(before, after)) return;
    // 追蹤器鎖錯也會整張臉一起跳，只有畫面能佐證真實位移。片頭沒有前一格可比。
    for (let offset = 1; offset <= run + 1; offset++)
      if (frames[wrap(before + offset)].motionFromPrevious === true) return;
    for (let offset = 0; offset < run; offset++)
      repaired[wrap(stretch.start + stretch.length + offset)] = frames[after];
  });
  return repaired;
}

// Render data `face` holds every MediaPipe FaceMesh point; these are the ones used.
const FACE = {
  jaw: [172, 136, 150, 149, 176, 148, 152, 377, 400, 378, 379, 365, 397],
  noseBase: 2,
  chin: 152,
  nostrils: [129, 358],
  nose: [2, 164, 167, 393, 97, 326, 98, 327],
  // Corner folds beside the mouth, both sides; split by which side of the midline.
  folds: [216, 206, 207, 205, 436, 426, 427, 425],
  values: 936,
};

const SMOOTHING = [1, 4, 6, 4, 1];

// 小幅抖動照常平均，快速移動時減少鄰格影響，避免轉向時嘴巴落後。
export function smoothTracking(frames) {
  const count = frames.length;
  const placed = frames.map(frame => {
    const scale = (frame.region[2] - frame.region[0]) / SIZE;
    const toVideo = points => points.map((value, i) => frame.region[i % 2] + value * scale);
    const outer = toVideo(frame.outer);
    return { outer, inner: toVideo(frame.inner), face: frame.face && toVideo(frame.face), scale,
      centre: [(outer[0] + outer[20]) / 2, (outer[1] + outer[21]) / 2],
      width: Math.hypot(outer[20] - outer[0], outer[21] - outer[1]) };
  });
  return frames.map((frame, index) => {
    const here = placed[index];
    const step = j => Math.hypot(placed[j].centre[0] - here.centre[0],
      placed[j].centre[1] - here.centre[1]) / here.width;
    const speed = Math.max(index ? step(index - 1) : 0, index + 1 < count ? step(index + 1) : 0);
    const influence = clamp((0.12 - speed) / 0.04, 0, 1);
    const near = SMOOTHING.map((weight, offset) =>
      [offset === 2 ? weight : weight * influence, index + offset - 2])
      .filter(([weight, j]) => weight && j >= 0 && j < count && step(j) <= 0.2);
    const total = near.reduce((sum, [weight]) => sum + weight, 0);
    const average = (name, low = 0, high = SIZE) => frame[name].map((_, i) => clamp(
      (near.reduce((sum, [weight, j]) => sum + weight * (placed[j][name] ?? placed[index][name])[i], 0) / total
        - frame.region[i % 2]) / here.scale, low, high));
    const smoothed = { ...frame, outer: average('outer'), inner: average('inner') };
    if (frame.face) smoothed.face = average('face', -3 * SIZE, 4 * SIZE);
    if (frame.eyeSpan !== undefined) smoothed.eyeSpan = near.reduce(
      (sum, [weight, j]) => sum + weight * (frames[j].eyeSpan ?? frame.eyeSpan) * placed[j].scale, 0) / total / here.scale;
    return smoothed;
  });
}

/** Authored anatomical fields driven by the decoded signed pose. */
export class CharacterBinding {
  constructor(asset, tuning = DEFAULT_TUNING) {
    this.tuning = tuning;
    if (asset.profile !== 'openvman.procedural-mouth.v1' || !asset.frames?.length)
      throw new Error('Video-derived character frames required');
    this.asset = asset;
    this.buffer = new Float32Array(asset.count * 7);
    this.cavity = new Float32Array((SEGMENTS + 2) * 7);
    this.ownTeeth = new Float32Array((SEGMENTS + 2) * 7);
    this.innerShift = new Float32Array(SEGMENTS * 2);
    this.outerShift = new Float32Array(SEGMENTS * 2);
    this.cachedIndex = -1;
    this.cached = null;
  }

  /** Everything that depends only on the video frame, reused across repaints. */
  restFrame(frameIndex) {
    const index = frameIndex % this.asset.frames.length;
    if (index === this.cachedIndex) return this.cached;
    const f = validateLipFrame(this.asset.frames[index]);
    const inner = Array.from({ length: SEGMENTS }, (_, i) => curve(f.inner, i / 4));
    const outer = Array.from({ length: SEGMENTS }, (_, i) => curve(f.outer, i / 4));
    const left = outer[0], right = outer[HALF];
    const width = Math.hypot(right[0] - left[0], right[1] - left[1]);
    if (width < 1 || width > SIZE) throw new Error('Unusable video lip width');
    const ex = [(right[0] - left[0]) / width, (right[1] - left[1]) / width];
    const ey = [-ex[1], ex[0]];
    const centre = [(left[0] + right[0]) / 2, (left[1] + right[1]) / 2];
    const local = point => [(point[0] - centre[0]) * ex[0] + (point[1] - centre[1]) * ex[1],
      (point[0] - centre[0]) * ey[0] + (point[1] - centre[1]) * ey[1]];
    const innerLocal = inner.map(local), outerLocal = outer.map(local);
    const seam = (innerLocal[SEGMENTS / 4][1] + innerLocal[3 * SEGMENTS / 4][1]) / 2;
    const innerHalf = Math.max(1, (innerLocal[HALF][0] - innerLocal[0][0]) / 2);
    const cornerY = (innerLocal[0][1] + innerLocal[HALF][1]) / 2;
    const cornerSide = innerHalf / (width / 2);
    // The mouth's real midline, which a turned head moves off the corner midpoint.
    // Opening and teeth centre here so they line up with the philtrum and chin.
    const midline = (innerLocal[SEGMENTS / 4][0] + innerLocal[3 * SEGMENTS / 4][0]
      + outerLocal[SEGMENTS / 4][0] + outerLocal[3 * SEGMENTS / 4][0]) / 4;
    const bottom = (SIZE - centre[1]) / width;
    // The person's own chin, jaw line and nose base when the data carries them
    // (render data `face`: every MediaPipe FaceMesh point, by its MediaPipe index).
    const face = f.face && Array.from({ length: f.face.length / 2 },
      (_, k) => local([f.face[k * 2], f.face[k * 2 + 1]]));
    const jawLine = face && FACE.jaw.map(id => face[id]).sort((a, b) => a[0] - b[0]);
    const jawY = x => {
      if (x <= jawLine[0][0]) return jawLine[0][1];
      for (let k = 1; k < jawLine.length; k++) if (x <= jawLine[k][0]) {
        const [a, b] = [jawLine[k - 1], jawLine[k]];
        return a[1] + (b[1] - a[1]) * (x - a[0]) / Math.max(1e-6, b[0] - a[0]);
      }
      return jawLine[jawLine.length - 1][1];
    };
    const jawHalf = face && Math.max(width * 0.6, (jawLine[jawLine.length - 1][0] - jawLine[0][0]) / 2);
    const noseBase = face && Math.max(...FACE.nose.map(id => face[id][1]));
    // How far the jaw carries the skin at a point: full under the lips, fading
    // towards the cheeks and over the neck so the crop edge never moves. With the
    // measured face the chin's own outline drops too, as in the original engine,
    // by the same share all along it (an uneven drop kinked the contour), and the
    // neck below takes up the rest over a span long enough not to fold.
    const lowerLip = outerLocal[3 * SEGMENTS / 4][1];
    const chinX = face && face[152][0];
    const TAIL = 0.25 * width, OUTLINE_SHARE = 0.6;
    const chinFade = (x, y) => {
      const edge = jawY(x);
      // The shadow just under the lower lip rides with it; squeezed, it became a dark line.
      const top = Math.min(lowerLip + 0.12 * width, edge - 0.1 * width);
      // Near the crop's bottom there is less neck to stretch, so the outline drops less.
      const tail = clamp(bottom * width - edge - 0.02 * width, 1e-3, TAIL);
      const atEdge = OUTLINE_SHARE * tail / TAIL;
      if (y <= edge) return 1 - (1 - atEdge) * smooth((y - top) / (edge - top));
      return atEdge * (1 - smooth((y - edge) / tail));
    };
    const jawReach = face
      // The jaw swings about its hinges, so the drop tapers from the chin all the way
      // out: moving the middle half as one piece flattened the chin's point into a
      // broad base with a corner on each side of the jawline.
      ? (x, y) => smooth((y / width + 0.02) / 0.3)
        * (1 - smooth((Math.abs(x - chinX) / jawHalf - JAW_TAPER_START) / (1 - JAW_TAPER_START)))
        * chinFade(x, y)
      : (x, y) => smooth((y / width + 0.02) / 0.3)
        * (1 - smooth((Math.abs(x - midline) / width - 0.5) / 0.65))
        * (1 - smooth((y / width - 0.78) / Math.max(0.05, bottom - 0.78)));
    // Above the mouth the skin follows the upper lip up to the nose base, which stays.
    const upwardSpan = face
      ? clamp((outerLocal[SEGMENTS / 4][1] - noseBase) / width * 0.9, 0.2, 0.6) : 0.42;
    // Sideways the skin follows the corner out to this person's corner fold; the
    // cheek beyond it barely moves with the mouth.
    const foldSpan = side => {
      if (!face) return 0.8;
      const points = FACE.folds.map(id => face[id]).filter(point => (point[0] < midline) === side < 0);
      if (!points.length) return 0.8;
      const corner = side < 0 ? outerLocal[0] : outerLocal[HALF];
      const reach = Math.min(...points.map(point => Math.hypot(point[0] - corner[0], point[1] - corner[1])));
      // Never as far as the face's own edge, which would dent against the hair.
      const edge = side < 0 ? corner[0] - jawLine[0][0] : jawLine[jawLine.length - 1][0] - corner[0];
      return clamp(Math.min(reach * 1.2, edge * 0.75) / width, 0.3, 1);
    };
    const sideSpan = [foldSpan(-1), foldSpan(1)];
    const origin = rayOrigin(f.outer);
    const grin = this.clipGrin();
    const rings = SUPPORT.map((t, ring) => outer.map((point, i) => {
      const ray = [point[0] - origin[0], point[1] - origin[1]];
      const edge = Math.min(...[0, 1].map(axis => Math.abs(ray[axis]) < 1e-6 ? Infinity
        : ((ray[axis] > 0 ? SIZE : 0) - origin[axis]) / ray[axis]));
      const boundary = [origin[0] + ray[0] * edge, origin[1] + ray[1] * edge];
      const source = [point[0] + (boundary[0] - point[0]) * t, point[1] + (boundary[1] - point[1]) * t];
      const [x, y] = local(source);
      const distance = Math.hypot(source[0] - point[0], source[1] - point[1]) / width;
      const vertical = Math.abs(Math.sin(i / SEGMENTS * 2 * Math.PI));
      // Skin follows the lips further sideways and down the chin than up towards
      // the nose, which stays still while the upper lip moves beneath it.
      const lateral = sideSpan[outerLocal[i][0] < midline ? 0 : 1];
      const span = lateral + (((i <= HALF) ? upwardSpan : 0.5) - lateral) * vertical;
      const envelope = ring ? 1 - smooth((t - 0.66) / 0.34) : 1;
      const follow = (1 - smooth(distance / span)) * envelope, jaw = jawReach(x, y) * envelope;
      // A grin's neutral mouth moves a wide patch of skin with it, fading well before
      // the crop edge, so the corners never tear away from the cheek.
      const neutral = grin.weight > 0
        ? (1 - smooth((Math.hypot(x - midline, y) / width - NEUTRAL_REACH[0]) / (NEUTRAL_REACH[1] - NEUTRAL_REACH[0]))) * envelope : 0;
      // Only skin the rig can actually move is replaced; the rest keeps the video's
      // own pixels instead of a resampled copy, so nose and cheeks never soften.
      return { source, local: [x, y], follow, jaw, neutral, changed: smooth(Math.max(follow, jaw, neutral) / 0.3) };
    }));
    this.cached = {
      region: f.region, inner, outer, innerLocal, outerLocal, width, ex, ey, centre, local,
      seam, innerHalf, rings, midline,
      innerLeft: Math.max(1, midline - innerLocal[0][0]),
      innerRight: Math.max(1, innerLocal[HALF][0] - midline),
      outerLeft: Math.max(1, width / 2 + midline),
      outerRight: Math.max(1, width / 2 - midline),
      tilt: (innerLocal[HALF][1] - innerLocal[0][1]) / 2 / width / Math.max(0.1, cornerSide),
      commissure: Math.max(0, width / 2 / innerHalf - 1),
      originalGap: Math.max(0.3, innerLocal[3 * SEGMENTS / 4][1] - innerLocal[SEGMENTS / 4][1]),
      bend: (cornerY - seam) / width / Math.max(0.1, cornerSide * cornerSide),
      thickness: innerLocal.map((point, i) => Math.abs(point[1] - outerLocal[i][1])),
      openingScale: this.clipReach() ?? clamp(f.eyeSpan
        // Measured across the characters, a straight ratio still left wide smiling
        // mouths opening more than the original engine, hence the power.
        ? (f.eyeSpan * MOUTH_TO_EYES / width) ** 1.5
        : (Math.abs(innerLocal[SEGMENTS / 4][1] - outerLocal[SEGMENTS / 4][1])
          + Math.abs(innerLocal[3 * SEGMENTS / 4][1] - outerLocal[3 * SEGMENTS / 4][1])) / 2 / width
          / NEUTRAL_THICKNESS, OPENING_SCALE[0], f.eyeSpan ? OPENING_SCALE[1] : 1),
      jawAtLips: outerLocal.map(point => jawReach(point[0], point[1])),
      // How much wider than a relaxed mouth this one rests (0 for a neutral mouth).
      smile: f.eyeSpan ? clamp(1 - f.eyeSpan * MOUTH_TO_EYES / width, 0, 0.4) : 0,
    };
    this.cachedIndex = index;
    return this.cached;
  }

  update(frameIndex, coefficients, pose) {
    if (!Number.isInteger(frameIndex) || frameIndex < 0
      || coefficients.length < 6 || !Array.from(coefficients).every(Number.isFinite))
      throw new Error('Invalid mouth controls or frame');
    const rest = this.restFrame(frameIndex);
    const { width, ex, ey } = rest;
    const weight = this.asset.frames[frameIndex % this.asset.frames.length].mouthWeight ?? 1;
    // 在動態平滑之後才縮小位移，以免上一格張嘴的慣性延續到遮擋物上。
    const tuning = weight === 1 ? this.tuning : { ...this.tuning, teeth: this.tuning.teeth * weight };
    const rawPose = pose || decodeMouthPose(coefficients, tuning);
    const controls = weight === 1 ? rawPose : {
      gap: rawPose.gap * weight, jaw: rawPose.jaw * weight, round: rawPose.round * weight,
      speaking: (rawPose.speaking ?? 1) * weight,
      expression: (rawPose.expression ?? rawPose.speaking ?? 1) * weight,
      dentalGap: (rawPose.dentalGap ?? rawPose.gap) * weight,
      dentalJaw: (rawPose.dentalJaw ?? rawPose.jaw) * weight,
      latent: (rawPose.latent ?? decodeMouthPose(coefficients, tuning).latent).map(v => v * weight),
    };
    const zero = Array.from(coefficients).every(value => value === 0);
    // Easing approaches zero but never reaches it; stop once the motion is invisible.
    const settled = Math.abs(controls.gap) + Math.abs(controls.jaw) + Math.abs(controls.round)
      + Math.abs(controls.speaking ?? 0) + Math.abs(controls.expression ?? 0) < 2e-3;
    const neutral = weight === 0 || (zero && settled);

    const jaw = soft(controls.jaw, MAX_JAW);
    const restExcess = Math.max(0, rest.originalGap / width - REST_SEAM);
    // A video whose mouth already rests open (a toothy smile in every frame) is shut
    // while speaking and opened from there, so it gets the whole range of motion, as
    // the original engine does. Only adding to its rest opening left a small flutter
    // of the lower lip over a fixed grin. Speech only: the stop sentinel eases back to
    // the video's own mouth. The weight grows with how far the rest is open, so a video
    // hovering at the threshold does not flip between the two from frame to frame.
    const restOpen = smooth(restExcess / 0.03);
    // In speech every mouth starts from shut lips, as the original's rest is shut: a
    // video resting slightly parted otherwise showed its own teeth through each pause.
    const talking = controls.speaking ?? 1;
    const speaking = restOpen * talking;
    const expression = controls.expression ?? talking;
    // A grin speaking from its neutral mouth lets its corners work as the original's do:
    // held still and pinched to a slit they looked glued shut while the middle opened.
    const relaxed = this.clipGrin().weight * expression * tuning.relax;
    const loosen = relaxed;
    const cornerHold = CORNER_HOLD * (1 - GRIN_CORNER_LOOSEN * loosen);
    const cornerTaper = CORNER_TAPER * (1 - GRIN_CORNER_LOOSEN * loosen);
    // A smile's smaller opening scale holds while it is kept; shut and opened afresh
    // it is a neutral mouth's, for the jaw as for the lips.
    const scale = rest.openingScale + (1 - rest.openingScale) * speaking;
    const rounding = soft(controls.round * ROUND_GAIN, 1);
    const pucker = Math.max(0, rounding);
    const closure = soft(Math.max(0, -controls.gap), MAX_CLOSURE);
    // Lips move the way the original engine moves them: each latent shifts every lip
    // point by a fixed amount (LIP_FIELD), so the jaw and lower lip do the opening, the
    // upper lip barely moves, and the corners drop and draw in a little.
    // Speech stays within about 32 latent units of rest (a wide 'ai' is about 30);
    // beyond that the reach eases off so a stray model output cannot fold the lips.
    const decoded = controls.latent ?? decodeMouthPose(coefficients, tuning).latent;
    const reachOut = Math.hypot(...decoded);
    const tame = reachOut > LATENT_REACH ? (LATENT_REACH + soft(reachOut - LATENT_REACH, 4)) / reachOut : 1;
    const latent = decoded.map(value => value * tame);
    const raw = (line, side) => {
      const s2 = side * side;
      const bend = line === 'upper' || line === 'outerUpper'
        ? smooth((Math.abs(side) - UPPER_LIP_BEND[0]) / (UPPER_LIP_BEND[1] - UPPER_LIP_BEND[0])) : 1;
      let x = 0, y = 0;
      for (let k = 0; k < 6; k++) {
        const c = LIP_FIELD[line][k];
        y += latent[k] * (c[0] + bend * (c[1] * s2 + c[2] * s2 * s2));
        x += latent[k] * (c[3] * side + c[4] * side * s2);
      }
      return [x, y];
    };
    // Both lips share their corner, as one vertex does in the original; fitted apart,
    // they left a sliver open at the corner and the opening read as a box.
    const PARTNER = { upper: 'lower', lower: 'upper', outerUpper: 'outerLower', outerLower: 'outerUpper' };
    const field = (line, side) => {
      const [x, y] = raw(line, side), own = raw(line, 1), other = raw(PARTNER[line], 1);
      const s2 = side * side;
      const cornerX = ((own[0] + other[0]) / 2 - own[0]) * side * s2;
      // The corners rise and fall less than the original's vertices say: on screen its
      // corner crease stays where the video has it, and dropping the corner with the
      // jaw turned a smile's corners down and folded the thin lip beside them.
      const cornerY = ((own[1] + other[1]) / 2 - own[1]) * s2 * s2 - cornerHold * s2 * s2 * (own[1] + other[1]) / 2;
      // Model outputs far outside speech must not drag the mesh off the face.
      // Only drawing in is rounding; a spread mouth (i, e) is left as it is.
      const inward = (x + cornerX) * side < 0 ? tuning.rounding : 1;
      return [soft((x + cornerX) * inward * scale, 0.12), soft((y + cornerY) * scale, 0.32)];
    };
    const open = Math.max(0, field('lower', 0)[1] - field('upper', 0)[1]);
    // Pauses in speech are shut, as the original's rest is; the video's own slight
    // parting comes back as the mouth opens, so wide openings keep their full height.
    const videoSeal = Math.max(speaking, talking * (1 - smooth(open / SEAL_RELEASE)));
    // A video resting with parted lips still has to seal for m, b and p.
    const sealShare = Math.max(smooth(closure / 0.03), videoSeal);
    // The opening's tips reach the video's real corner: stopping short left its corner
    // crease as a dark notch beyond the opening, which read as a split lip.
    const innerExpand = CORNER_REACH * rest.commissure * smooth(open / 0.1) * (1 - pucker);

    const innerShift = this.innerShift, outerShift = this.outerShift;
    // How much of the video's own parting each lip point closes, for the seam's texture.
    const sealedApart = (this.sealedApart ??= new Float32Array(SEGMENTS)).fill(0);
    const { midline, innerLeft, innerRight } = rest;
    const sideOf = x => clamp((x - midline) / (x < midline ? innerLeft : innerRight), -1, 1);
    let maxMotion = 0;
    if (neutral) {
      innerShift.fill(0);
      outerShift.fill(0);
    } else {
      for (let i = 0; i < SEGMENTS; i++) {
        const x = rest.innerLocal[i][0], side = sideOf(x), upper = i <= HALF;
        const [lipX, lipY] = field(upper ? 'upper' : 'lower', side);
        const [outerX, outerY] = field(upper ? 'outerUpper' : 'outerLower', side);
        // Towards the corner the inner lip moves with the outer one, since the original
        // shares the corner between them; apart, a strong sideways pull (f, v) pushed the
        // inner corner past the outer one and folded the lip there.
        const reach = smooth((Math.abs(side) - 0.45) / 0.4);
        innerShift[i * 2] = width * (lipX + (outerX - lipX) * reach) + (x - midline) * innerExpand;
        innerShift[i * 2 + 1] = width * (lipY + (outerY - lipY) * reach);
      }
      // The original's lips overlap a little at rest, so they only part once the
      // opening clears that overlap: small openings stay shut and wide ones read a few
      // hundredths smaller. The overlap is shared as its field shares the closing.
      // Towards the corners the opening narrows to a thin slit, as the original's does;
      // left at full height it ended in a rounded dark blob at each corner.
      // A grin's neutral mouth narrows from the middle out, an almond like the
      // original's: holding full height to the taper above left it square, its upper
      // edge humped either side of the middle into an 'm'.
      const almond = relaxed * GRIN_ALMOND;
      for (let i = 1; i < HALF; i++) {
        const lower = SEGMENTS - i, side = Math.abs(sideOf(rest.innerLocal[i][0]));
        const parting = innerShift[lower * 2 + 1] - innerShift[i * 2 + 1];
        if (parting <= 0) continue;
        const squeeze = cornerTaper * smooth((side - 0.5) / 0.5) * parting;
        // Taken from the sides and given to the middle, so the opening keeps its area
        // and follows the speech as before (the mean of side² across the mouth is 1/3).
        const rounded = Math.min(parting - squeeze, almond * (side * side - 1 / 3) * parting);
        innerShift[i * 2 + 1] += squeeze * 0.3 + rounded * 0.5;
        innerShift[lower * 2 + 1] -= squeeze * 0.7 + rounded * 0.5;
      }
      // Only the parting the field adds is taken back; the video's own is sealed below.
      const overlapLift = (this.overlapLift ??= new Float32Array(SEGMENTS)).fill(0);
      for (let i = 1; i < HALF; i++) {
        const lower = SEGMENTS - i, side = sideOf(rest.innerLocal[i][0]);
        const parting = innerShift[lower * 2 + 1] - innerShift[i * 2 + 1];
        const press = LIP_OVERLAP * width * scale * (1 - side * side);
        // The whole lower lip rises, as the original's overlapping lip does; raising
        // only its inner edge thickened the lip on every opening.
        const lift = Math.min(press, Math.max(0, parting));
        innerShift[lower * 2 + 1] -= lift;
        overlapLift[lower] = lift;
      }
      // Sealing closes the video's own parting where it actually is: one profile for
      // the whole lip met in the middle and left a dark crescent open at the sides.
      const sealShift = (this.sealShift ??= new Float32Array(SEGMENTS)).fill(0);
      sealedApart.fill(0);
      const shutOverlap = i => SEAL_OVERLAP * speaking * Math.abs(Math.sin(i / SEGMENTS * 2 * Math.PI));
      if (sealShare > 0) for (let i = 1; i < HALF; i++) {
        const lower = SEGMENTS - i;
        // Only the video's own parting: the opening just added must survive.
        const apart = rest.innerLocal[lower][1] - rest.innerLocal[i][1];
        if (apart <= 0) continue;
        // Lips that only touch leave a sub-pixel slit, and antialiasing lets the
        // video's open mouth show through it as a dark line; shut, they overlap a little.
        const closed = apart * sealShare + shutOverlap(i);
        sealedApart[i] = sealedApart[lower] = apart * sealShare;
        // The lower lip does the closing, as the jaw does in the original: a smile's
        // parting is deepest mid-mouth, so an upper lip taking its share sagged there
        // into an 'm' over the opening and swelled.
        sealShift[i] = closed * SEAL_UPPER_SHARE;
        sealShift[lower] = -closed * (1 - SEAL_UPPER_SHARE);
        innerShift[i * 2 + 1] += sealShift[i];
        innerShift[lower * 2 + 1] += sealShift[lower];
      }
      // Contact is enforced after combining the signed fields, so a negative
      // latent still presses the lips together instead of being clipped away.
      for (let i = 1; i < HALF; i++) {
        const lower = SEGMENTS - i;
        const upperY = rest.innerLocal[i][1] + innerShift[i * 2 + 1];
        const lowerY = rest.innerLocal[lower][1] + innerShift[lower * 2 + 1];
        // Never wider than the video's own contact, or contact would pry its lips apart.
        const minimumGap = Math.min(0.3 * Math.abs(Math.sin(i / SEGMENTS * 2 * Math.PI)),
          rest.innerLocal[lower][1] - rest.innerLocal[i][1]) - shutOverlap(i);
        const correction = Math.max(0, minimumGap - (lowerY - upperY));
        innerShift[i * 2 + 1] -= correction * 0.35;
        innerShift[lower * 2 + 1] += correction * 0.65;
      }
      // The corner moves by the average of its two neighbours, one on each lip, so
      // neither crosses over it when the lips move unevenly near the corner.
      for (const [corner, up, down] of [[0, 1, SEGMENTS - 1], [HALF, HALF - 1, HALF + 1]])
        innerShift[corner * 2 + 1] = (innerShift[up * 2 + 1] + innerShift[down * 2 + 1]) / 2;
      for (let i = 0; i < SEGMENTS; i++) {
        const upper = i <= HALF;
        const [dx, dy] = field(upper ? 'outerUpper' : 'outerLower', sideOf(rest.innerLocal[i][0]));
        const inner = innerShift[i * 2 + 1];
        outerShift[i * 2] = width * dx;
        // Shutting a mouth that rests open moves each whole lip, as the original does;
        // moving only the inner edges stretched the lips thick over the teeth.
        outerShift[i * 2 + 1] = width * dy + sealShift[i] * SEAL_OUTER_FOLLOW - overlapLift[i];
        // Each lip keeps close to its own thickness: the original's inner and outer
        // edges move apart only a little, and the fitted fields, taken separately, let
        // a thin upper lip swell by half or fold its outer edge past the inner one near
        // the corners. Only the outer edge is moved, so the opening is untouched.
        const innerY = rest.innerLocal[i][1] + inner, outerY = rest.outerLocal[i][1] + outerShift[i * 2 + 1];
        // Shutting a mouth that rests open slides each lip over the teeth rather than
        // fattening it: counting all of that stretch as thickness left smiling lips a
        // third thicker than the original's, and none of it folded the skin below.
        // A grin stretches its lips to a thread at the corners; shut and speaking they
        // round out towards the middle's thickness, or the mouth reads as a duck bill.
        const side = sideOf(rest.innerLocal[i][0]), middle = rest.thickness[upper ? SEGMENTS / 4 : 3 * SEGMENTS / 4];
        const rounded = middle * (1 - 0.55 * side * side);
        const thickness = rest.thickness[i] + Math.max(0, rounded - rest.thickness[i]) * GRIN_ROUNDING * speaking
          + Math.abs(sealShift[i]) * (1 - SEAL_OUTER_FOLLOW) * SEAL_STRETCH_KEPT;
        const kept = clamp(upper ? innerY - outerY : outerY - innerY,
          thickness * LIP_THICKNESS_KEPT[0], thickness * LIP_THICKNESS_KEPT[1]) * (1 + (tuning.lips - 1) * expression);
        outerShift[i * 2 + 1] = (upper ? innerY - kept : innerY + kept) - rest.outerLocal[i][1];
      }
      // That limit follows each lip's own outer edge; when both outer edges close in hard
      // it can push the inner lips past each other, so they are made to meet instead.
      for (let i = 1; i < HALF; i++) {
        const lower = SEGMENTS - i;
        const upperY = rest.innerLocal[i][1] + innerShift[i * 2 + 1];
        const lowerY = rest.innerLocal[lower][1] + innerShift[lower * 2 + 1];
        // Measured lips may already overlap a little; only crossing beyond that is undone.
        const allowed = Math.min(0, rest.innerLocal[lower][1] - rest.innerLocal[i][1]) - shutOverlap(i);
        const short = allowed - (lowerY - upperY);
        if (short <= 0) continue;
        innerShift[i * 2 + 1] -= short / 2;
        innerShift[lower * 2 + 1] += short / 2;
      }
      for (let i = 0; i < SEGMENTS; i++)
        maxMotion = Math.max(maxMotion, Math.hypot(innerShift[i * 2], innerShift[i * 2 + 1]),
          Math.hypot(outerShift[i * 2], outerShift[i * 2 + 1]));
    }
    const gap = Math.max(SHUT_GAP, rest.originalGap
      + innerShift[(3 * SEGMENTS / 4) * 2 + 1] - innerShift[(SEGMENTS / 4) * 2 + 1]);
    // A rest-open mouth that speech shut opens afresh, so its interior is drawn like any
    // other's; measured from its rest it would stay the squeezed video teeth.
    const opening = gap - rest.originalGap * (1 - videoSeal) - SHUT_GAP * videoSeal;
    // Newly exposed oral area gradually reveals the mouth interior. Existing oral
    // pixels keep their video texture for closure and lateral-only motion. The
    // millionth absorbs rounding left over from sealing, which is not an opening.
    const exposure = smooth(Math.max(0, opening - 1e-6) / (width * 0.03));

    // A grin speaks from a neutral mouth of our own: the mouth and the skin around it
    // draw in and its raised corners come down, by one smooth field over the whole
    // patch, so lips and cheek move together.
    const grin = this.clipGrin(), settle = neutral ? 0 : relaxed;
    const neutralShift = (x, y, reach) => {
      if (!(settle > 0) || !(reach > 0)) return [0, 0];
      const along = clamp((x - midline) / (width / 2), -1.5, 1.5);
      return [-(x - midline) * NEUTRAL_NARROW * settle * reach,
        grin.raise * width * Math.min(1, along * along) * NEUTRAL_LOWER * settle * reach];
    };
    const innerNeutral = (this.innerNeutral ??= new Float32Array(SEGMENTS * 2)).fill(0);
    for (let i = 0; i < SEGMENTS; i++) {
      const [nx, ny] = neutralShift(rest.innerLocal[i][0], rest.innerLocal[i][1], 1);
      innerNeutral[i * 2] = nx; innerNeutral[i * 2 + 1] = ny;
      maxMotion = Math.max(maxMotion, Math.hypot(innerShift[i * 2] + nx, innerShift[i * 2 + 1] + ny));
    }

    // Subpixel coverage also avoids a resampling discontinuity at exact zero. Counted with the
    // smile let go: without it, lips resting between two words showed the video's smile again.
    const activity = Math.min(1, maxMotion / 0.3);

    const buffer = this.buffer;
    const write = (target, index, x, y, u, v, material, a, b) => {
      const at = index * 7;
      target[at] = x; target[at + 1] = y; target[at + 2] = u; target[at + 3] = v;
      target[at + 4] = material; target[at + 5] = a; target[at + 6] = b;
    };
    const world = (point, dx, dy) => [point[0] + dx * ex[0] + dy * ey[0], point[1] + dx * ex[1] + dy * ey[1]];
    // The chin goes down with the middle of the lower lip, as in the original engine.
    const chin = width * field('outerLower', 0)[1];
    const targetInner = this.targetInner ??= Array.from({ length: SEGMENTS }, () => [0, 0]);
    for (let i = 0; i < SEGMENTS; i++) {
      const point = world(rest.inner[i], innerShift[i * 2] + innerNeutral[i * 2],
        innerShift[i * 2 + 1] + innerNeutral[i * 2 + 1]);
      targetInner[i] = point;
      // The video's closed mouth has a dark seam here. Stretched open it would outline
      // the opening with a second contour, so an open lip samples just past that seam.
      // Sealing a video's own parting squeezes its dark inner lip edge, and any teeth
      // the tracked edge overlaps, into the shut seam; sampling from further out on the
      // lip keeps the closed line thin and the lip free of white streaks. A smile's dark
      // corners reach most of the way through its thin lips there, so the crop deepens
      // towards the corners or the shut seam ran dark to each corner.
      const toCorner = smooth((Math.abs(sideOf(rest.innerLocal[i][0])) - 0.35) / 0.5);
      const seamCrop = 0.2 * exposure
        + (SEAL_CROP + SEAL_CORNER_CROP * toCorner) * smooth(sealedApart[i] / (width * 0.02));
      const u = rest.inner[i][0] + (rest.outer[i][0] - rest.inner[i][0]) * seamCrop;
      const v = rest.inner[i][1] + (rest.outer[i][1] - rest.inner[i][1]) * seamCrop;
      // Attribute slots: how wet the inner lip is, and how much of this pixel is replaced.
      write(buffer, i, point[0], point[1], u / SIZE, v / SIZE, 0, 1, 1);
      const lipDx = outerShift[i * 2];
      const lipDy = outerShift[i * 2 + 1] - rest.jawAtLips[i] * chin;
      for (let ring = 0; ring < SUPPORT.length; ring++) {
        const { source, local, follow, jaw: reach, neutral: settles, changed } = rest.rings[ring][i];
        const [nx, ny] = neutralShift(local[0], local[1], settles);
        const moved = world(source, lipDx * follow + nx, reach * chin + lipDy * follow + ny);
        write(buffer, (ring + 1) * SEGMENTS + i, moved[0], moved[1], source[0] / SIZE, source[1] / SIZE, 0, 0, changed);
      }
    }
    // The interior fans out from the middle of the opening itself. The mean of every
    // point sat close under the upper lip on a strongly curved smile, and the fan then
    // reached over the lip where the opening's outline is concave.
    const top = targetInner[SEGMENTS / 4], bottom = targetInner[3 * SEGMENTS / 4];
    const middleX = (top[0] + bottom[0]) / 2, middleY = (top[1] + bottom[1]) / 2;
    const mouthUv = (x, y) => {
      const p = rest.local([x, y]);
      return [(p[0] - midline) / (p[0] < midline ? rest.outerLeft : rest.outerRight),
        (p[1] - rest.seam) / width];
    };
    let restX = 0, restY = 0;
    for (let i = 0; i < SEGMENTS; i++) { restX += rest.inner[i][0] / SEGMENTS; restY += rest.inner[i][1] / SEGMENTS; }
    const centreUv = mouthUv(middleX, middleY);
    write(this.cavity, 0, middleX, middleY, centreUv[0], centreUv[1], 2, restX / SIZE, restY / SIZE);
    for (let i = 0; i <= SEGMENTS; i++) {
      const point = targetInner[i % SEGMENTS], source = rest.inner[i % SEGMENTS];
      const uv = mouthUv(point[0], point[1]);
      write(this.cavity, i + 1, point[0], point[1], uv[0], uv[1], 1, source[0] / SIZE, source[1] / SIZE);
    }
    // Where the video itself shows teeth they are the best there are: this person's own, in their
    // own light. They hang from the skull, so they stay where the frame has them and the lips
    // move over them. Drawn over the shaded interior; the lips, drawn last, cover the rest.
    const shown = smooth((rest.originalGap / width - REST_SEAM) / 0.03) * smooth((gap / width - 0.02) / 0.03);
    let ownTeeth = null;
    if (shown > 0 && !neutral && tuning.teeth > 0) {
      ownTeeth = this.ownTeeth;
      const add = (index, [x, y], inside) => {
        const uv = mouthUv(x, y);
        write(ownTeeth, index, x, y, uv[0], uv[1], 3 + inside, x / SIZE, y / SIZE);
      };
      add(0, [restX, restY], 1);
      for (let i = 0; i <= SEGMENTS; i++) add(i + 1, rest.inner[i % SEGMENTS], 0);
    }
    const toUv = point => [point[0] / SIZE, point[1] / SIZE];
    const lowerLipEdge = (rest.innerLocal[3 * SEGMENTS / 4][1] + innerShift[(3 * SEGMENTS / 4) * 2 + 1] - rest.seam) / width;
    const upperLipEdge = (rest.innerLocal[SEGMENTS / 4][1] + innerShift[(SEGMENTS / 4) * 2 + 1] - rest.seam) / width;
    const lower = rest.outerLocal[3 * SEGMENTS / 4], inner = rest.innerLocal[3 * SEGMENTS / 4];
    const probe = fraction => world(rest.centre, 0, inner[1] + (lower[1] - inner[1]) * fraction);
    // A held wide vowel retracts the row so it shows as a sliver, not buck teeth;
    // closed rows still meet (s, x). Tying this to the lip or to the live jaw made
    // the row slide with every syllable and vanish whenever the jaw crossed zero.
    const skullEdge = Math.max(Math.min(-0.012, upperLipEdge + 0.015),
      -0.012 - 0.15 * softPositive((controls.dentalGap ?? controls.gap) - 0.1, 0.02)
        * smooth(((controls.dentalJaw ?? controls.jaw) + 0.02) / 0.14));
    // A lip lifted high (i, s, or a jaw the model reads as shut) bared a wall of upper
    // teeth meeting the lower row; past a modest band most of the lift carries the row's
    // visible edge up with it, as the original engine shows the rows parting.
    // Narrow openings keep the upper row behind the lip: a sliver there was shaded so
    // close to the lip that it read as a paler, thicker lip. Opened wider, the row shows
    // below the lip, as people's do when they talk.
    // The row hangs from the skull, eased like the rest of the teeth: tied to the lip it
    // slid with every syllable.
    const upperShowing = tuning.teeth * UPPER_TEETH_SHOWING
      * smooth(((controls.dentalGap ?? controls.gap) - UPPER_TEETH_FROM[0]) / (UPPER_TEETH_FROM[1] - UPPER_TEETH_FROM[0]));
    // Turned right down, both rows go well behind the lips: an edge level with a lip is soft, and half of it showed.
    const tucked = 0.03 * (1 - Math.min(1, tuning.teeth * 5));
    const upperEdge = Math.min(skullEdge, upperLipEdge) + upperShowing - tucked;
    // A narrow opening is nearly all lower teeth; a wide one shows the mouth above them.
    const teethShare = LOWER_TEETH_SHARE[0] + (LOWER_TEETH_SHARE[1] - LOWER_TEETH_SHARE[0])
      * smooth((lowerLipEdge - upperLipEdge) / 0.12);
    return {
      skin: buffer, cavity: this.cavity, ownTeeth, ownTeethShown: shown * Math.min(1, tuning.teeth), neutral, opening, gap, width, exposure, activity,
      coefficients: Array.from(coefficients).slice(0, 6),
      pose: { gap: open - closure, jaw, round: rounding },
      // Upper teeth hang from the skull just below the rest seam; lower teeth ride
      // the jaw, tucked behind the uppers until it opens.
      dental: {
        upperEdge,
        // Lower teeth follow the lower lip down, never rising past the upper row; with
        // the jaw closed (s, x) the lip stays high and the rows meet. No jaw gate: speech
        // keeps crossing zero jaw, and gating made the row jump back to the seam.
        // A video resting with the mouth open shows its rows meeting mid-opening, so the
        // lower row starts that far above the lower lip and keeps it as the jaw opens.
        // A wide opening shows a full row; a narrow one keeps interior above it.
        // Rows meet where the skull holds the upper row, so a lifted edge leaves them apart.
        lowerEdge: Math.max(skullEdge + 0.01, lowerLipEdge + tucked - Math.max(
          tuning.teeth * clamp(teethShare * (lowerLipEdge - upperLipEdge), LOWER_TEETH_SHOWING[0], LOWER_TEETH_SHOWING[1]),
          (rest.innerLocal[3 * SEGMENTS / 4][1] - rest.seam) / width * (1 - speaking) * Math.min(1, tuning.teeth * 5))),
        bend: rest.bend, tilt: rest.tilt,
        // How far a mouth resting open is held shut, for the crease where its lips meet.
        sealed: speaking,
        upperLip: upperLipEdge,
        // The real aperture, not the change from rest: a video resting with parted lips
        // is already open, and must not go dim or flicker when it starts to speak.
        opening: gap / width,
        // How far from the middle the opening has unzipped; beyond it, the lips still touch.
        reach: 0.42 + 0.75 * smooth(open / 0.12) + rest.originalGap / width * 4,
        lipProbe: toUv(probe(0.55)),
        cheekProbes: [...toUv(world(rest.centre, -width * 0.72, 0)), ...toUv(world(rest.centre, width * 0.72, 0))],
      },
    };
  }

  /**
   * How far this clip's mouth is from a neutral one, grinning over bared teeth or smiling
   * shut, and how high its corners sit. Worked out once per clip from the tracked points:
   * per frame it followed tracking noise and shook the corners.
   */
  clipGrin() {
    if (this.grinOfClip === undefined) {
      const frames = this.asset.frames, raises = [];
      let apart = 0;
      for (const frame of frames) {
        const o = frame.outer, i = frame.inner, mouth = Math.hypot(o[20] - o[0], o[21] - o[1]);
        if (!(mouth > 0)) continue;
        if ((i[31] - i[11]) / mouth > REST_SEAM + 0.03) apart++;
        raises.push(((i[11] + i[31]) / 2 - (i[1] + i[21]) / 2) / mouth);
      }
      raises.sort((a, b) => a - b);
      this.grinOfClip = {
        weight: Math.max(smooth((apart / Math.max(1, frames.length) - 0.4) / 0.3), this.clipSmile()),
        raise: Math.max(0, raises[Math.floor(raises.length / 2)] ?? 0),
      };
    }
    return this.grinOfClip;
  }

  /** How much this clip smiles, 0 to 1, bared teeth or not; 0 when it carries no face points. */
  clipSmile() {
    const [left, right] = FACE.nostrils.map(id => id * 2);
    const widths = this.asset.frames.filter(({ face }) => face).map(({ face, outer }) =>
      Math.hypot(outer[20] - outer[0], outer[21] - outer[1])
        / Math.max(1e-6, Math.hypot(face[right] - face[left], face[right + 1] - face[left + 1])))
      .sort((a, b) => a - b);
    if (!widths.length) return 0;
    const [rest, smiling] = SMILE_WIDTH;
    return smooth((widths[Math.floor(widths.length / 2)] - rest) / (smiling - rest));
  }

  /**
   * How far this person's jaw opens the mouth, against its width: one number for the whole
   * clip, since a nod shortens the measured face and must not shrink the opening with it.
   * Null when the data carries no face points.
   */
  clipReach() {
    if (this.reachOfClip === undefined) {
      const lengths = this.asset.frames.filter(({ face }) => face).map(({ face, outer }) => {
        const [nose, chin] = [FACE.noseBase * 2, FACE.chin * 2];
        return Math.hypot(face[chin] - face[nose], face[chin + 1] - face[nose + 1])
          / Math.hypot(outer[20] - outer[0], outer[21] - outer[1]);
      }).sort((a, b) => a - b);
      this.reachOfClip = lengths.length
        ? clamp(lengths[Math.floor(lengths.length / 2)] / LOWER_FACE, ...LOWER_FACE_SCALE) : null;
    }
    return this.reachOfClip;
  }

  region(frameIndex) {
    return this.restFrame(frameIndex).region;
  }
}
