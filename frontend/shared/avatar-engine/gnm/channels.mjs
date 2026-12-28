/**
 * Turns the mouth model's controls into face channels, one 40 ms step at a time.
 *
 * A photo character is a 3D face: its mouth is posed by channels such as jawOpen, not by moving lip points.
 * For every step this finds the channels whose lips lie closest to the ones the controls ask for, each between
 * 0 and 1, and close to the step before. It is the fit the character was judged with, which saw the whole
 * sentence at once; here only the past is known.
 */
import { LIP_FIELD } from "../character-adapter.mjs";
import { CHANNELS, COST, GRAM, TO_CHANNELS } from "./channel-table.mjs";

export { CHANNELS };

// Photo channels were fitted with this gain curve. The video rig stretches its lips separately.
export const GNM_OPENING = 1.3;
const OPEN_FROM = [0.02, 0.07];
const REACH = 32;

// What each control does to the lips: the v2 mouth's table, one row of 20 numbers per control.
const FIELD = LIP_FIELD.upper.map((upper, k) => [...upper, ...LIP_FIELD.lower[k], ...LIP_FIELD.outerUpper[k], ...LIP_FIELD.outerLower[k]]);
const CONTROLS = FIELD.length;
const POINTS = FIELD[0].length;
const COUNT = CHANNELS.length;
const RIDGE = 1e-3;
const SMOOTH = 0.05;
const ITERATIONS = 40;
const LINE_AT = Array.from({ length: 9 }, (_, i) => i / 8);

const ease = (value) => {
  const t = Math.max(0, Math.min(1, value));
  return t * t * (3 - 2 * t);
};

// Least squares of a line [y0, y2, y4] through nine points of a lip: (BᵀB)⁻¹Bᵀ, worked out once.
const LINE_FIT = (() => {
  const rows = LINE_AT.map((s) => [1, s ** 2, s ** 4]);
  const m = [0, 1, 2].map((i) => [0, 1, 2].map((j) => rows.reduce((sum, r) => sum + r[i] * r[j], 0)));
  const cofactor = (r, c) => {
    const [a, b] = [0, 1, 2].filter((i) => i !== r), [d, e] = [0, 1, 2].filter((i) => i !== c);
    return ((r + c) % 2 ? -1 : 1) * (m[a][d] * m[b][e] - m[a][e] * m[b][d]);
  };
  const det = [0, 1, 2].reduce((sum, c) => sum + m[0][c] * cofactor(0, c), 0);
  return [0, 1, 2].map((i) => rows.map((r) => r.reduce((sum, v, j) => sum + (cofactor(j, i) / det) * v, 0)));
})();

/** Lips that would pass through each other stop where they touch, each giving way by half. */
function seal(field) {
  const give = LINE_AT.map((s) => {
    const y = (line) => field[line * 5] + field[line * 5 + 1] * s ** 2 + field[line * 5 + 2] * s ** 4;
    return Math.max(0, y(0) - y(1)) / 2;
  });
  if (!give.some(Boolean)) return field;
  LINE_FIT.forEach((weights, term) => {
    const moved = weights.reduce((sum, w, i) => sum + w * give[i], 0);
    for (let line = 0; line < 4; line++) field[line * 5 + term] += line % 2 ? moved : -moved;
  });
  return field;
}

/** Controls to the 20 numbers of the lip field, in mouth widths. */
export function lipField(controls, opening = GNM_OPENING) {
  let gap = 0, length = 0;
  for (let k = 0; k < CONTROLS; k++) gap += controls[k] * (FIELD[k][5] - FIELD[k][0]);
  const wider = 1 + (opening - 1) * ease((gap - OPEN_FROM[0]) / (OPEN_FROM[1] - OPEN_FROM[0]));
  for (let k = 0; k < CONTROLS; k++) length += (controls[k] * wider) ** 2;
  length = Math.sqrt(length);
  const tame = length > REACH ? (REACH + 4 * Math.tanh((length - REACH) / 4)) / length : 1;
  const field = new Float64Array(POINTS);
  for (let k = 0; k < CONTROLS; k++) {
    for (let p = 0; p < POINTS; p++) field[p] += controls[k] * wider * tame * FIELD[k][p];
  }
  return seal(field);
}

const STEP = (() => {
  // Largest eigenvalue of GRAM by power iteration: the step size the fit is stable with.
  let v = Array(COUNT).fill(1), size = 1;
  for (let n = 0; n < 200; n++) {
    const next = GRAM.map((row) => row.reduce((sum, g, i) => sum + g * v[i], 0));
    size = Math.hypot(...next);
    v = next.map((x) => x / size);
  }
  return 1 / (2 * (size * 1.01 + RIDGE * Math.max(...COST) + SMOOTH));
})();

export class ChannelSolver {
  constructor() { this.last = new Float64Array(COUNT); }

  /** The mouth at rest: what comes next owes nothing to the last sentence. */
  reset() { this.last.fill(0); }

  /** Channels for one step of controls. */
  step(controls, opening = GNM_OPENING) {
    const field = lipField(controls, opening), wanted = new Float64Array(COUNT), before = this.last;
    for (let p = 0; p < POINTS; p++) for (let c = 0; c < COUNT; c++) wanted[c] += field[p] * TO_CHANNELS[p][c];
    let now = Float64Array.from(before), ahead = Float64Array.from(before), t = 1;
    for (let n = 0; n < ITERATIONS; n++) {
      const next = new Float64Array(COUNT);
      for (let c = 0; c < COUNT; c++) {
        let slope = RIDGE * COST[c] * ahead[c] + SMOOTH * (ahead[c] - before[c]) - wanted[c];
        for (let i = 0; i < COUNT; i++) slope += GRAM[c][i] * ahead[i];
        next[c] = Math.max(0, Math.min(1, ahead[c] - 2 * STEP * slope));
      }
      const later = (1 + Math.sqrt(1 + 4 * t * t)) / 2;
      for (let c = 0; c < COUNT; c++) ahead[c] = next[c] + ((t - 1) / later) * (next[c] - now[c]);
      now = next;
      t = later;
    }
    this.last = now;
    return now;
  }
}
