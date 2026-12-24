import assert from 'node:assert/strict'
import test from 'node:test'

import { MouthDynamics } from '../../../../shared/avatar-engine/character-adapter.mjs'
import { FramePlayer } from '../../../../shared/avatar-engine/frame-player.mjs'

function backgroundAt(x, y) { return [60 + x + y, 90 + x + 2 * y, 120 + x + y, 100 + x + y] }

function fixture({ frame = 0, estimateOffset = 0 } = {}) {
  const width = 64, height = 40, original = new Uint8ClampedArray(width * height * 4)
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const offset = (y * width + x) * 4
    original.set(backgroundAt(x, y), offset)
  }
  let pixels = original.slice()
  const video = { readyState: 2, currentTime: (frame + estimateOffset + 0.1) / 25, videoWidth: width, videoHeight: height }
  const draws = [], patches = [], stack = []
  const context = {
    globalAlpha: 0.4, globalCompositeOperation: 'screen',
    save() { stack.push([this.globalAlpha, this.globalCompositeOperation]) },
    restore() { [this.globalAlpha, this.globalCompositeOperation] = stack.pop() },
    clearRect() { pixels.fill(0) },
    drawImage(source, ...args) {
      // 帶來源矩形的那幾次只是補右上角，補得好不好由引擎自己的 frame-sync 測試驗。
      if (source === video && args.length > 4) { patches.push(args.slice(4)); return }
      draws.push({ source, alpha: this.globalAlpha, composite: this.globalCompositeOperation })
      if (source === video) pixels = original.slice()
    },
    getImageData() { throw new Error('顯示用的畫布不可以讀回像素') },
  }
  const canvas = { width, height, getContext: () => context }
  const player = Object.assign(Object.create(FramePlayer.prototype), {
    readMarker: () => frame % 7,
    canvas, video, context, controls: new Float32Array(12), videoFrame: -1, paints: [],
    skin: {}, surface: {}, skinContext: { clearRect() {}, drawImage() {} }, dynamics: new MouthDynamics(),
    clean: { width: 0, height: 0 }, cleanContext: { drawImage() {} },
    binding: { region: () => [4, 10, 12, 18], update: index => ({ index }) },
    renderer: { render() {} },
  })
  return { player, video, context, draws, patches, original, pixels: () => pixels }
}

test('the real player follows the marker, not the playback estimate', () => {
  for (let frame = 0; frame < 14; frame++) {
    const f = fixture({ frame, estimateOffset: 2 })
    f.player.draw()
    assert.equal(f.player.videoFrame, frame)
  }
})

test('every new video frame has its marked corner painted over, inside the corner only', () => {
  const f = fixture({ frame: 3 })
  f.player.draw()
  assert.ok(f.patches.length > 0)
  for (const [x, y, w, h] of f.patches) assert.ok(x >= 48 && x + w <= 64 && y >= 0 && y + h <= 16)
})

test('player drawing uses full opacity and restores the host canvas state', () => {
  const f = fixture()
  f.player.draw()
  assert.equal(f.draws[0].alpha, 1)
  assert.equal(f.context.globalAlpha, 0.4)
  assert.equal(f.context.globalCompositeOperation, 'screen')
})

test('a new ready motion video is selected even when the old video is not ready', () => {
  const f = fixture()
  f.player.video = { readyState: 0 }
  f.player.videoSource = () => f.video
  f.player.draw()
  assert.equal(f.draws[0]?.source, f.video)
})

test('a video without a renderable frame does not read or alter canvas pixels', () => {
  const f = fixture()
  f.video.readyState = 0
  f.player.draw()
  assert.deepEqual(f.draws, [])
  assert.deepEqual(f.pixels(), f.original)
})

test('per-frame diagnostics remain bounded during continued playback', () => {
  const f = fixture()
  for (let frame = 0; frame < 350; frame++) f.player.draw()
  assert.equal(f.player.paints.length, 300)
})
