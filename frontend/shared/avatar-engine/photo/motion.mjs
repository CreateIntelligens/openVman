/**
 * How someone sitting still moves: slow sways that never repeat in step, a small nod and raised brows when the
 * voice picks up. `voice` is how open the mouth is, 0 when nobody speaks.
 */
export function createMotion() {
  let last = 0, slow = 0, quick = 0, nod = 0, brow = 0, talking = 0;
  const wave = (t, ...parts) => parts.reduce((sum, [size, period, phase]) => sum + size * Math.sin(2 * Math.PI * t / period + phase), 0);
  return (t, voice) => {
    const dt = Math.min(0.1, Math.max(0, t - last)), ease = seconds => 1 - Math.exp(-dt / seconds);
    last = t;
    quick += (voice - quick) * ease(0.12);
    slow += (voice - slow) * ease(0.9);
    talking += ((slow > 0.02 ? 1 : 0) - talking) * ease(0.8);
    const stress = Math.max(0, quick - slow);
    nod += (stress - nod) * ease(0.28);
    brow += (stress - brow) * ease(0.3);
    const more = 1 + 0.6 * talking;
    return {
      turn: more * wave(t, [0.030, 7.3, 0], [0.016, 4.1, 1.3], [0.008, 2.3, 4]),
      nod: more * wave(t, [0.016, 6.1, 2], [0.009, 3.4, 0.4]) + 0.30 * nod,
      tilt: more * wave(t, [0.016, 9.7, 1], [0.008, 5.3, 3]),
      lean: more * wave(t, [0.0034, 9.1, 0], [0.0015, 5.7, 1.1]), drift: wave(t, [0.0035, 8.3, 0.7]), breath: wave(t, [0.0022, 3.9, 0]),
      brow: Math.min(0.5, 2.2 * brow) + Math.max(0, wave(t, [0.12, 5.7, 2.2], [0.08, 3.1, 0])),
    };
  };
}
