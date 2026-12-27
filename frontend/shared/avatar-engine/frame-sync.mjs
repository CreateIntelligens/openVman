const FRAME_RATE = 25;

/** The frame whose index has this marker phase, nearest the playback position. */
export function frameFromMarker(phase, seconds) {
  const estimate = Math.floor(seconds * FRAME_RATE);
  for (let frame = estimate - 3; frame <= estimate + 3; frame++)
    if (frame >= 0 && frame % 7 === phase) return frame;
  return estimate;
}

/**
 * Which frame of the clip is on screen, from the timestamp the browser reports for it
 * (`requestVideoFrameCallback`), or from the marker in the clip's corner where it reports
 * none. The timestamp is both cheaper and more often right: reading the marker makes the
 * browser hand the whole frame to the CPU, and video compression often leaves that small
 * patch unchanged for a frame or more. On a clip with numbered frames the timestamp named
 * the right one 92 to 97 times in 100, the marker 41 to 78.
 */
export function frameOnScreen(video, mediaTime, readMarker) {
  return mediaTime === undefined
    ? frameFromMarker(readMarker(video), video.currentTime)
    : Math.max(0, Math.round(mediaTime * FRAME_RATE));
}

/**
 * 影片此刻顯示的是第幾秒，從 `VideoFrame` 讀；讀不到或不可信時回 undefined。
 * 只拿時間、不拿它來畫：把快照畫上畫布會多傳一次畫面給顯示卡，透明影片的主執行緒會多用近一成。
 * Firefox 的時間一律是 0，照用嘴會停在第一格，所以要跟瀏覽器回報的時間對過：解碼可能比回報的
 * 多走幾格，但不會更早。影片循環回開頭的那一格也會被當成不可信，只差那一格。
 */
export function drawnTime(video, mediaTime) {
  if (typeof VideoFrame !== "function") return undefined;
  let snapshot;
  try {
    snapshot = new VideoFrame(video);
  } catch {
    return undefined; // 影片剛啟動，或瀏覽器不允許。
  }
  const seconds = snapshot.timestamp / 1e6;
  snapshot.close();
  const trusted = mediaTime === undefined
    ? Math.abs(seconds - video.currentTime) <= 1.5 / FRAME_RATE
    : seconds >= mediaTime - 0.5 / FRAME_RATE && seconds <= mediaTime + 1;
  return trusted ? seconds : undefined;
}

/** A marker reader with a two-pixel canvas of its own, so the visible one is never read. */
export function createMarkerReader(canvas = document.createElement("canvas")) {
  canvas.width = canvas.height = 2;
  const context = canvas.getContext("2d", { willReadFrequently: true });
  return (video) => {
    context.drawImage(video, video.videoWidth - 2, 0, 2, 2, 0, 0, 2, 2);
    const { data } = context.getImageData(0, 0, 2, 2);
    let sum = 0;
    for (let i = 0; i < data.length; i += 4) sum += data[i] + data[i + 1] + data[i + 2];
    return Math.round(sum / 12 / 40);
  };
}

// The marker is 4 pixels wide and compression spreads it to 8 at most (24 clips). Covering
// more replaced clean background, and showed as a square where a pattern crossed it.
const CORNER = 8;
const STRIPS = 4;

/**
 * Paint over the marker from the clean pixels beside and below it: the column to its left
 * drawn across, then the row under it blended in towards the bottom, so neither edge shows.
 * Drawn from the video, because reading pixels back is what this file exists to avoid.
 */
export function coverFrameMarker(context, video, width, height) {
  const size = Math.min(CORNER, width - 1, height - 1);
  if (size <= 0) return;
  const across = video.videoWidth / width, down = video.videoHeight / height, left = width - size;
  context.clearRect(left, 0, size, size);
  context.globalCompositeOperation = "source-over";
  context.globalAlpha = 1;
  context.drawImage(video, (left - 1) * across, 0, across, size * down, left, 0, size, size);
  for (let strip = 0; strip < STRIPS; strip++) {
    context.globalAlpha = (strip + 0.5) / STRIPS;
    context.drawImage(video, left * across, size * down, size * across, down,
      left, strip * size / STRIPS, size, size / STRIPS);
  }
  context.globalAlpha = 1;
}
