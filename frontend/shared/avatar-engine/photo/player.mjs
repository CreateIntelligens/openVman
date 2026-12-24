/** Shows a photo character. Takes the place of FramePlayer, so the engine's sound and mouth model stay as they are. */
import { ChannelSolver } from "./channels.mjs";
import { createMotion } from "./motion.mjs";
import { createScene } from "./scene.mjs";

const SPEAKING = 6;
const FADE_SECONDS = 0.07;
const FIT_EVERY = 0.5;
const BLINK_SECONDS = 0.09;

// Default, least and most, as the v2 mouth allows them.
const TUNING = { opening: [1.3, 0.8, 2], lips: [1, 0.7, 1.5], rounding: [1, 0, 2.5], relax: [1, 0, 1], teeth: [1, 0, 1.8], speed: [1, 0.4, 2.5] };

/** A complete, bounded set: what is missing or not a number keeps its default. */
export function resolvePhotoTuning(values) {
  return Object.fromEntries(Object.entries(TUNING).map(([name, [initial, least, most]]) => {
    const value = values?.[name];
    return [name, Number.isFinite(value) ? Math.max(least, Math.min(most, value)) : initial];
  }));
}

export class PhotoPlayer {
  constructor(THREE, canvas, character, pictures, tuning, options = {}) {
    this.canvas = canvas;
    this.character = character;
    this.scene = options.scene ?? createScene(THREE, canvas, options);
    this.scene.show(character, pictures);
    this.motion = createMotion();
    this.solver = new ChannelSolver();
    this.controls = new Float32Array(SPEAKING + 1);
    this.videoFrame = 0;
    this.setTuning(tuning);
    this.said = {};
    this.present = this.arriving = 0;
    this.nextFit = 0;
    this.blinkAt = 2;
    this.running = false;
  }

  /** Takes the v2 mouth's settings; lips and relax would change the photo itself and do nothing here. */
  setTuning(values) { this.tuning = resolvePhotoTuning(values); }

  /**
   * The model's step on show and the one after it. Each is solved once, in order, as the sound reaches it. Steps are
   * told apart as objects, not by their numbers: in a pause they are all alike, and every one shuts the mouth further.
   */
  setControls(current, next, phase = 0) {
    if (current !== this.step?.controls) {
      this.step = current === this.ahead?.controls ? this.ahead : this.solve(current);
      this.ahead = null;
    }
    if (next && next !== this.ahead?.controls) this.ahead = this.solve(next);
    const share = next ? phase : 0;
    for (let i = 0; i <= SPEAKING; i++) this.controls[i] = next ? current[i] + (next[i] - current[i]) * share : current[i];
    const { channels } = this.character, to = next ? this.ahead.weights : this.step.weights;
    this.wanted = Object.fromEntries(channels.slice(0, to.length).map((name, i) => [name, this.step.weights[i] + (to[i] - this.step.weights[i]) * share]));
  }

  solve(controls) { return { controls, weights: this.solver.step(controls, this.tuning.opening) }; }

  /** Stop speaking: the mouth fades shut while painting, or at once when it is not. */
  releaseControls() {
    this.controls.fill(0);
    this.step = this.ahead = this.wanted = null;
    this.solver.reset();
    if (!this.running) { this.present = this.arriving = 0; this.said = {}; }
  }

  /** What the mouth does now. Between speech and silence it fades by how much of it is there. */
  mouth(seconds) {
    const speaking = this.wanted && this.controls[SPEAKING] > 0, step = seconds / FADE_SECONDS, kept = Math.exp(-step), goal = speaking ? 1 : 0;
    if (speaking) {
      // Slower than the sound is smoother; sooner is not possible, only sharper turns.
      const { speed } = this.tuning, over = speed < 1 ? 0.09 * (1 / speed - 1) : 0.08, near = 1 - Math.exp(-seconds / Math.max(over, 1e-4));
      const from = this.eased ?? this.wanted;
      this.eased = Object.fromEntries(Object.entries(this.wanted).map(([name, v]) => [name, from[name] + (v - from[name]) * near]));
      this.said = speed === 1 ? this.wanted : speed < 1 ? this.eased
        : Object.fromEntries(Object.entries(this.wanted).map(([name, v]) => [name, Math.max(0, Math.min(1, v + 0.5 * (speed - 1) * (v - this.eased[name])))]));
    } else this.eased = null;
    const behind = goal - this.arriving;
    this.present = goal - (goal - this.present + behind * step) * kept;
    this.arriving = goal - behind * kept;
    const { rounding } = this.tuning, share = { mouthPucker: rounding, mouthFunnel: rounding }, soften = this.character.soften ?? {};
    return Object.fromEntries(Object.entries(this.said).map(([name, v]) => [name, Math.min(1.2, v * (share[name] ?? 1)) * (soften[name] ?? 1) * this.present]));
  }

  draw() {
    const now = performance.now() / 1000, seconds = Math.min(0.1, Math.max(0, now - (this.last ?? now)));
    this.last = now;
    if (now > this.nextFit) { this.nextFit = now + FIT_EVERY; this.scene.fit(); }
    const weights = this.shown = this.mouth(seconds);
    if (now > this.blinkAt + 2 * BLINK_SECONDS) this.blinkAt = now + 2 + Math.random() * 3;
    weights.blink = this.character.eyes?.length !== 2 || this.character.blink === false ? 0 : Math.max(0, 1 - Math.abs(now - this.blinkAt - BLINK_SECONDS) / BLINK_SECONDS);
    const motion = this.motion(now, (weights.jawOpen ?? 0) + 0.5 * (weights.mouthLowerDown ?? 0));
    weights.browInnerUp = motion.brow;
    weights.browOuterUp = 0.7 * motion.brow;
    this.scene.draw(weights, motion, this.tuning);
  }

  start() {
    if (this.running) return;
    this.running = true;
    const paint = () => {
      if (!this.running) return;
      this.draw();
      this.raf = requestAnimationFrame(paint);
    };
    this.raf = requestAnimationFrame(paint);
  }

  pause() { this.running = false; cancelAnimationFrame(this.raf); }

  dispose() { this.pause(); this.scene.dispose(); }
}
