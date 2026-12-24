import type { AvatarEngine } from "../../shared/avatar-engine/index.mjs";
import { watchPlaybackClock } from "../../shared/speech/tts/playbackClockWatch";
import { decodedAudioBufferToPcmChunks, INTERRUPTED_RESUME_MS } from "./audio";
import type { EngineAssets, NewEngine } from "./avatarAssets";
import { OpenVmanAvatarError } from "./errors";
import { AvatarRuntime } from "./runtime";
import type { OpenVmanAvatarAudioOutput } from "./types";

// Host pushPcm has no end-of-speech signal: treat a pause this long as the end,
// but only once the buffered audio is nearly used up. Ending earlier would make
// the engine play out everything it holds before it accepts the next chunk.
const IDLE_GRACE_MS = 300;
const IDLE_POLL_MS = 50;
// The engine withholds its last ~160 ms until the end is declared, so declare it
// slightly before that to keep the tail gapless.
const FINISH_BELOW_SECONDS = 0.3;

// The SDK creates one runtime per page. Only the new engines own both rendering and audio.
export class EngineRuntime {
  private stopWatchingVideo?: () => void;
  private stopAwaitingGesture?: () => void;
  private videoUrl = "";
  private generation = 0;
  private idleTimer?: number;
  private cancelClock?: () => void;
  private destroyed = false;
  private streaming = false;
  private usedMicrophone = false;
  private completion = Promise.resolve();

  private constructor(
    private readonly engine: AvatarEngine,
    private readonly onError: (error: Error) => void,
  ) {}

  static async create(
    origin: string,
    kind: NewEngine,
    audioOutput: OpenVmanAvatarAudioOutput,
    onSpeakingChange: (speaking: boolean) => void,
    onError: (error: Error) => void,
    onStall: () => void,
  ): Promise<EngineRuntime> {
    const runtimeBaseUrl = `${origin}/static/sdk/engine/`;
    const moduleUrl = `${runtimeBaseUrl}core/index.mjs`;
    const module: typeof import("../../shared/avatar-engine/index.mjs") =
      await import(/* @vite-ignore */ moduleUrl);
    const visible = document.getElementById("canvas_video") as HTMLCanvasElement;
    // One canvas is on the page and one character is shown for its lifetime. gnm needs it for WebGL, and
    // a canvas cannot be both, so the engine's 2D one then stays off the page, unused.
    const canvases = kind === "gnm"
      ? { canvas: document.createElement("canvas"), gnmCanvas: visible }
      : { canvas: visible };
    const engine = await module.AvatarEngine.create({
      ...canvases, runtimeBaseUrl, audioOutput, onSpeakingChange, onError,
    });
    const runtime = new EngineRuntime(engine, onError);
    engine.subscribe(() => {
      if (!engine.speaking) {
        runtime.cancelClock?.();
        runtime.cancelClock = undefined;
      } else {
        runtime.cancelClock ??= watchPlaybackClock({
          timers: window,
          isPlaying: () => engine.speaking,
          clock: () => engine.audioContext.currentTime,
          resume: () => engine.prepare(),
          onUnrecovered: onStall,
        });
      }
    });
    return runtime;
  }

  get videoAwaitingGesture(): boolean {
    return !!this.stopAwaitingGesture;
  }

  watchVideo(onStall: (state: { paused: boolean; readyState: number }) => void): void {
    this.stopWatchingVideo?.();
    const video = this.engine.visibleVideo;
    if (!video) return;
    this.stopWatchingVideo = AvatarRuntime.monitorVideo(
      video, () => !this.videoAwaitingGesture, onStall,
    );
  }

  async loadCharacter(assets: EngineAssets): Promise<void> {
    // The original script keeps drawing even when paused. Never replace its global.
    const original = window.characterVideo;
    if (original) {
      original.pause();
      original.removeAttribute("src");
      original.load();
    }
    if (!assets.video) {
      await this.engine.loadGnmCharacter(assets.base, { payload: assets.payload });
      return;
    }
    this.videoUrl = URL.createObjectURL(assets.video);
    try {
      await this.engine.loadCharacter(assets.base, {
        payload: assets.payload, videoUrl: this.videoUrl,
      });
    } catch (error) {
      if ((error as Error)?.name !== "NotAllowedError") throw error;
      this.stopAwaitingGesture = AvatarRuntime.retryPlayback(this.engine.video, () => {
        this.stopAwaitingGesture = undefined;
      });
    }
  }

  watchGlContext(onLost: () => void): () => void {
    const canvas = this.engine.surfaceCanvas;
    if (!canvas) return () => {};
    canvas.addEventListener("webglcontextlost", onLost);
    return () => canvas.removeEventListener("webglcontextlost", onLost);
  }

  // The engine buffers on its own sample clock, independent of the legacy speech lead.
  expectSpeech(_text: string): void {}

  async playAudio(source: Blob | ArrayBuffer): Promise<void> {
    if (this.destroyed) return;
    this.interrupt();
    const generation = this.generation;
    await this.prepare();
    const encoded = source instanceof Blob ? await source.arrayBuffer() : source;
    if (generation !== this.generation) return;
    const decoded = await this.engine.audioContext.decodeAudioData(encoded);
    for (const chunk of decodedAudioBufferToPcmChunks(decoded)) {
      if (generation !== this.generation) return;
      await this.engine.appendPcm(chunk);
    }
    if (generation === this.generation) await this.engine.finishAudio();
  }

  async pushPcm(chunk: Int16Array): Promise<void> {
    if (this.destroyed || !chunk.length) return;
    const generation = this.generation;
    window.clearTimeout(this.idleTimer);
    await this.prepare();
    if (generation !== this.generation) return;
    this.streaming = true;
    try {
      await this.engine.appendPcm(chunk);
    } finally {
      // Also after a failure: finishing is what lets the engine accept speech again.
      if (generation === this.generation) this.finishWhenIdle(IDLE_GRACE_MS);
    }
  }

  private finishWhenIdle(delayMs: number): void {
    window.clearTimeout(this.idleTimer);
    this.idleTimer = window.setTimeout(() => {
      if (this.engine.speaking && this.engine.bufferedSeconds > FINISH_BELOW_SECONDS) {
        this.finishWhenIdle(IDLE_POLL_MS);
        return;
      }
      void this.untilIdle().catch(this.onError);
    }, delayMs);
  }

  private async prepare(): Promise<void> {
    const { audioContext } = this.engine;
    try {
      // 系統沒放行時 resume() 不會結束，不限時的話回答會一直卡著；規則跟原版相同（audio.ts）。
      const state = audioContext.state as string;
      await (state === "interrupted" || (state === "suspended" && this.usedMicrophone)
        ? Promise.race([
          this.engine.prepare(),
          new Promise((_resolve, reject) => window.setTimeout(
            () => reject(new Error("The audio clock did not resume.")), INTERRUPTED_RESUME_MS,
          )),
        ])
        : this.engine.prepare());
    } catch (error) {
      if (this.destroyed || this.engine.audioContext.state === "running") throw error;
      throw new OpenVmanAvatarError(
        "AUTOPLAY_BLOCKED",
        "Audio playback requires a user gesture.",
      );
    }
  }

  /** Same as AvatarAudio.unlock(): starts the clock inside the microphone's gesture. */
  async unlock(): Promise<void> {
    this.usedMicrophone = true;
    if (!this.destroyed) await this.engine.prepare().catch(() => {});
  }

  untilIdle(): Promise<void> {
    window.clearTimeout(this.idleTimer);
    if (this.streaming) {
      this.streaming = false;
      this.completion = this.engine.finishAudio();
    }
    return this.completion;
  }

  interrupt(): void {
    this.generation++;
    window.clearTimeout(this.idleTimer);
    this.streaming = false;
    this.completion = Promise.resolve();
    this.engine.stop();
  }

  rebuild(): Promise<void> { return this.prepare(); }

  destroy(): void {
    this.destroyed = true;
    this.interrupt();
  }

  dispose(): void {
    this.stopWatchingVideo?.();
    this.stopAwaitingGesture?.();
    this.cancelClock?.();
    this.engine.dispose();
    if (this.videoUrl) URL.revokeObjectURL(this.videoUrl);
  }
}
