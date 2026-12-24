/**
 * What a person may turn up or down in how a mouth is drawn, without training the model again.
 * `suggested` is where a mouth still looks natural; `min` and `max` are what the engine accepts.
 */
export const MOUTH_TUNING = Object.freeze({
  // How far an open mouth opens. Shut lips stay shut whatever this says.
  opening: Object.freeze({ initial: 1.3, min: 0.8, max: 2, suggested: Object.freeze([1.1, 1.6]) }),
  // Thickness of the lips while speaking, against the person's own.
  lips: Object.freeze({ initial: 1, min: 0.7, max: 1.5, suggested: Object.freeze([0.85, 1.2]) }),
  // How far the corners draw in on rounded sounds.
  rounding: Object.freeze({ initial: 1, min: 0, max: 2.5, suggested: Object.freeze([0.7, 1.6]) }),
  // How much of a smile is let go while speaking: 0 keeps it all, 1 speaks from a neutral mouth.
  relax: Object.freeze({ initial: 1, min: 0, max: 1, suggested: Object.freeze([0.6, 1]) }),
  // How much of the teeth shows in the opening.
  teeth: Object.freeze({ initial: 1, min: 0, max: 1.8, suggested: Object.freeze([0.6, 1.3]) }),
  // How quickly the mouth follows the sound.
  speed: Object.freeze({ initial: 1, min: 0.4, max: 2.5, suggested: Object.freeze([0.8, 1.5]) }),
});

export const DEFAULT_TUNING = Object.freeze(Object.fromEntries(
  Object.entries(MOUTH_TUNING).map(([name, { initial }]) => [name, initial]),
));

/** A complete, bounded set: what is missing or not a number keeps its default. */
export function resolveTuning(values = {}) {
  return Object.fromEntries(Object.entries(MOUTH_TUNING).map(([name, { initial, min, max }]) => {
    const value = values?.[name];
    return [name, Number.isFinite(value) ? Math.max(min, Math.min(max, value)) : initial];
  }));
}
