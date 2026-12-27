import { coverFrameMarker, createMarkerReader, drawnTime, frameOnScreen } from "./frame-sync.mjs";
import { CharacterBinding, MouthDynamics, decodeMouthPose } from "./character-adapter.mjs";
import { SurfaceRenderer } from "./renderer.mjs";
import { DEFAULT_TUNING, resolveTuning } from "./tuning.mjs";

// No side of the drawn mouth goes past this, however large the person is in the picture.
const MAX_SURFACE = 720;

/** Video decoding and compositing use DOM coordinates, independently of GPU coordinates. */
export class FramePlayer {
  constructor(canvas, video, character, tuning) {
    this.canvas = canvas;
    this.video = video;
    this.character = character;
    // Left on the GPU, and never read back: either would convert every video frame to
    // pixels on the CPU.
    this.context = canvas.getContext("2d");
    this.readMarker = createMarkerReader();
    // Clean pixels of the mouth region of the current video frame, so a paint on the
    // same frame restores only that region instead of converting the whole video again.
    this.clean = document.createElement("canvas");
    this.cleanContext = this.clean.getContext("2d");
    // The video's pixels go in one for one and the mouth is drawn at twice their number, so
    // coming back they are averaged in exact pairs. Scaled by odd amounts both ways, as before,
    // the skin around a speaking mouth kept only some four fifths of its detail.
    this.skinSize = Math.max(...character.frames.map(({ region }) => this.wholePixels(region)[2]));
    this.surfaceScale = Math.min(2, MAX_SURFACE / this.skinSize);
    this.skin = document.createElement("canvas");
    this.skin.width = this.skin.height = this.skinSize;
    this.skinContext = this.skin.getContext("2d");
    this.surface = document.createElement("canvas");
    this.surface.width = this.surface.height = Math.round(this.skinSize * this.surfaceScale);
    this.binding = new CharacterBinding(character, resolveTuning(tuning));
    this.renderer = new SurfaceRenderer(this.surface, character);
    this.controls = new Float32Array(12);
    this.dynamics = new MouthDynamics();
    this.videoFrame = 0;
    this.paints = [];
    this.running = false;
  }

  /**
   * Paint the current video frame and mouth. The animation loop passes force=false: a
   * new video frame is copied once, later paints of the same frame only restore the
   * mouth region, and a resting mouth on an unchanged frame is not painted at all.
   * Direct callers always repaint in full.
   */
  draw(force = true) {
    if (this.videoSource) this.video = this.videoSource();
    if (this.video.readyState < 2) return;
    const started = performance.now();
    const { context: ctx, canvas, video } = this;
    const presented = this.presentedFrame(video);
    const fresh = force || presented === undefined || presented !== this.lastPresented
      || !this.cleanRegion;
    // Paint rate varies, so the pose eases by elapsed time rather than per paint.
    const elapsed = Math.min(0.1, (started - (this.lastDraw ?? started)) / 1000);
    this.lastDraw = started;
    const tuning = this.binding.tuning ?? DEFAULT_TUNING;
    const pose = this.dynamics.step(decodeMouthPose(this.controls, tuning), elapsed * tuning.speed);
    ctx.save();
    ctx.globalAlpha = 1;
    if (fresh) {
      ctx.globalCompositeOperation = "copy";
      // After a seek the last reported time may still be the old frame's; the marker is not.
      const reported = force ? undefined : this.mediaTime;
      const paint = () => ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      // 從回呼到畫完之間，影片可能已經換到下一格；畫的前後各看一次，換了就重畫，畫面與嘴型才是同一格。
      const before = drawnTime(video, reported);
      paint();
      const time = drawnTime(video, reported);
      if (time !== before) paint();
      this.videoFrame = frameOnScreen(video, time ?? reported, this.readMarker);
      coverFrameMarker(ctx, video, canvas.width, canvas.height);
      this.lastPresented = presented;
    }
    const geometry = this.binding.update(this.videoFrame, this.controls, pose);
    this.lastGeometry = geometry;
    const overlay = !geometry.neutral && geometry.activity > 0;
    if (!fresh && !overlay && !this.overlaid) {
      ctx.restore();
      return;
    }
    const [x, y, right, bottom] = this.binding.region(this.videoFrame);
    if (fresh) this.keepCleanRegion(x, y, right, bottom);
    else this.restoreCleanRegion();
    this.overlaid = overlay;
    // A neutral control vector keeps the source frame byte-for-byte: sending
    // the crop through two resamplers would soften a resting mouth.
    if (overlay) {
      const [left, top, side] = this.wholePixels([x, y, right, bottom]), all = this.skinSize;
      this.skinContext.clearRect(0, 0, all, all);
      this.skinContext.drawImage(canvas, left, top, side, side, 0, 0, side, side);
      this.renderer.render(geometry, this.skin, [(right - x) / all, (x - left) / all, (y - top) / all]);
      ctx.globalCompositeOperation = "source-over";
      ctx.globalAlpha = geometry.activity;
      const drawn = side * this.surfaceScale;
      ctx.drawImage(this.surface, 0, 0, drawn, drawn, left, top, side, side);
    }
    ctx.restore();
    this.paints.push({
      at: performance.now(),
      durationMs: performance.now() - started,
      frame: this.videoFrame,
      controls: Array.from(this.controls),
    });
    if (this.paints.length > 300) this.paints.shift();
  }

  /** The square of whole video pixels around a crop, kept inside the frame: [left, top, side]. */
  wholePixels([x, y, right, bottom]) {
    const { width, height } = this.canvas;
    let left = Math.floor(x), top = Math.floor(y);
    const side = Math.min(width, height, Math.max(Math.ceil(right) - left, Math.ceil(bottom) - top));
    left = Math.max(0, Math.min(left, width - side));
    top = Math.max(0, Math.min(top, height - side));
    return [left, top, side];
  }

  /** The decoder's presented-frame counter, or undefined where the browser has none. */
  presentedFrame(video) {
    if (typeof video.requestVideoFrameCallback !== "function") return undefined;
    if (this.watchedVideo !== video) {
      if (this.watchedVideo) this.watchedVideo.cancelVideoFrameCallback?.(this.frameCallback);
      this.watchedVideo = video;
      this.presented = this.mediaTime = undefined;
      const watch = (_, metadata) => {
        if (this.watchedVideo !== video) return;
        this.presented = metadata.presentedFrames;
        this.mediaTime = metadata.mediaTime;
        this.frameCallback = video.requestVideoFrameCallback(watch);
      };
      this.frameCallback = video.requestVideoFrameCallback(watch);
    }
    // Until the first callback lands we cannot tell frames apart, so every paint is fresh.
    return this.presented;
  }

  keepCleanRegion(left, top, right, bottom) {
    const { clean, cleanContext, canvas } = this;
    // Whole pixels only: a fractional copy would be resampled on the way back.
    const x = Math.max(0, Math.floor(left)), y = Math.max(0, Math.floor(top));
    const width = Math.min(canvas.width, Math.ceil(right)) - x;
    const height = Math.min(canvas.height, Math.ceil(bottom)) - y;
    if (clean.width !== width || clean.height !== height) {
      clean.width = width;
      clean.height = height;
    }
    cleanContext.globalCompositeOperation = "copy";
    cleanContext.drawImage(canvas, x, y, width, height, 0, 0, width, height);
    this.cleanRegion = [x, y, width, height];
  }

  restoreCleanRegion() {
    const [x, y, width, height] = this.cleanRegion;
    // Cleared first so transparent pixels of an alpha video do not blend with the old mouth.
    this.context.clearRect(x, y, width, height);
    this.context.globalCompositeOperation = "source-over";
    this.context.drawImage(this.clean, x, y);
  }

  /** Coefficients arrive every 40 ms; blending between them removes the staircase. */
  setControls(current, next, phase = 0) {
    for (let i = 0; i < this.controls.length; i++) {
      this.controls[i] = next ? current[i] + (next[i] - current[i]) * phase : current[i];
    }
  }

  /** Takes effect on the next paint, mid-sentence included. */
  setTuning(values) { this.binding.tuning = resolveTuning(values); }

  /** Stop speaking: the mouth eases shut while painting, or at once when it is not. */
  releaseControls() {
    this.controls.fill(0);
    if (!this.running) this.dynamics.snap();
  }

  /** Pose a frozen frame directly; live playback eases through draw() instead. */
  holdControls(vector) {
    this.controls.set(vector);
    this.dynamics.snap(decodeMouthPose(this.controls, this.binding?.tuning));
  }

  start() {
    if (this.running) return;
    this.running = true;
    const draw = () => {
      if (!this.running) return;
      this.draw(false);
      this.raf = requestAnimationFrame(draw);
    };
    this.raf = requestAnimationFrame(draw);
  }

  async freeze(seconds = 2) {
    this.video.pause();
    if (this.video.currentTime !== seconds) {
      const sought = new Promise((resolve) =>
        this.video.addEventListener("seeked", resolve, { once: true }),
      );
      this.video.currentTime = seconds;
      await sought;
    }
    this.draw();
  }

  pause() { this.running = false; cancelAnimationFrame(this.raf); }

  dispose({ keepVideo = false } = {}) {
    this.pause();
    this.watchedVideo?.cancelVideoFrameCallback?.(this.frameCallback);
    this.watchedVideo = null;
    if (!keepVideo) this.video.pause();
    this.renderer.dispose();
  }
}
