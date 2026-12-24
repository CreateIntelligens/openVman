import assert from 'node:assert/strict';
import { test } from 'node:test';
import { coverFrameMarker, createMarkerReader, frameFromMarker, frameOnScreen } from '../frame-sync.mjs';

test('the marker names the frame even when the playback position is up to three frames off', () => {
  for (let frame = 0; frame < 30; frame++) for (const off of [-3, -1, 0, 2, 3])
    if (frame + off >= 0) assert.equal(frameFromMarker(frame % 7, (frame + off + 0.1) / 25), frame);
});

test('a frame that reports its time is never read back; one that does not is told by its marker', () => {
  const never = () => { throw new Error('the marker must not be read'); };
  for (let frame = 0; frame < 300; frame++)
    // Players hand the time over in whole microseconds, a little either side of the frame's.
    for (const drift of [-1e-6, 0, 1e-6]) assert.equal(frameOnScreen({}, frame / 25 + drift, never), frame);
  assert.equal(frameOnScreen({ currentTime: 0.41 }, undefined, () => 4), 11);
});

test('the marker reader decodes every phase from two pixels of its own canvas', () => {
  for (let phase = 0; phase < 7; phase++) {
    const drawn = [];
    const canvas = { getContext: () => ({
      drawImage: (_, ...args) => drawn.push(args),
      getImageData: (x, y, w, h) => ({ data: new Uint8ClampedArray(w * h * 4).fill(phase * 40 + 9) }),
    }) };
    assert.equal(createMarkerReader(canvas)({ videoWidth: 720 }), phase);
    assert.deepEqual([canvas.width, canvas.height, drawn], [2, 2, [[718, 0, 2, 2, 0, 0, 2, 2]]]);
  }
});

/** A canvas that really samples its source, so what the patch leaves behind can be looked at. */
function painted(width, height, scale, markerSize) {
  const ground = (x, y) => 60 + x + 2 * y;
  const video = { videoWidth: width * scale, videoHeight: height * scale };
  const source = (x, y) => {
    const [px, py] = [Math.floor(x / scale), Math.floor(y / scale)];
    return px >= width - markerSize && py < markerSize ? 255 : ground(px, py);
  };
  const pixels = Array.from({ length: height }, (_, y) => Array.from({ length: width }, (_, x) => source(x * scale, y * scale)));
  const context = {
    globalAlpha: 1,
    clearRect(x, y, w, h) { for (let j = y; j < y + h; j++) for (let i = x; i < x + w; i++) pixels[j][i] = 0; },
    drawImage(_, sx, sy, sw, sh, dx, dy, dw, dh) {
      assert.ok(sx >= 0 && sy >= 0 && sx + sw <= video.videoWidth && sy + sh <= video.videoHeight, 'stays inside the video');
      for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
        if (x < dx || x >= dx + dw || y < dy || y >= dy + dh) continue;
        const value = source(sx + (x + 0.5 - dx) / dw * sw, sy + (y + 0.5 - dy) / dh * sh);
        pixels[y][x] = pixels[y][x] * (1 - this.globalAlpha) + value * this.globalAlpha;
      }
    },
  };
  coverFrameMarker(context, video, width, height);
  assert.equal(context.globalAlpha, 1);
  return { pixels, ground };
}

test('the marked corner is painted over from its surroundings and nothing else changes', () => {
  for (const scale of [1, 2]) for (const marker of [4, 8, 12]) {
    const { pixels, ground } = painted(64, 40, scale, marker);
    for (let y = 0; y < 40; y++) for (let x = 0; x < 64; x++) {
      if (x >= 48 && y < 16) assert.ok(Math.abs(pixels[y][x] - ground(x, y)) <= 20, `${x},${y}: ${pixels[y][x]} vs ${ground(x, y)}`);
      else assert.equal(pixels[y][x], ground(x, y), `${x},${y}`);
    }
  }
});

test('covering the marker stays inside a tiny canvas', () => { painted(8, 4, 1, 2); });
