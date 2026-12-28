/** Clean up the tracked lips of a whole clip before anything is drawn from them. */
import { SIZE } from './character-adapter.mjs';

const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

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

/** 載入人物時用的整套整理。跳點修復可以借鄰格的形狀，但嘴要不要收起來看的是影片當格。 */
export function prepareTrack(frames) {
  return smoothTracking(repairTrackingJumps(frames)).map((frame, index) => {
    const { mouthWeight, ...shape } = frame;
    const own = frames[index].mouthWeight;
    return own === undefined ? shape : { ...shape, mouthWeight: own };
  });
}
