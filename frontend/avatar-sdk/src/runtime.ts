import { inflate } from "pako/lib/inflate.js"; // 只要解壓縮；從 "pako" 匯入會連壓縮程式一起打包

import {
  installFrameSyncMarkerRepair,
  type FrameSyncMarkerRepair,
} from "../../shared/avatar/avatarFrameSyncRepair";
import type { AvatarAssets } from "./avatarAssets";
import { OpenVmanAvatarError } from "./errors";
import {
  installIdleLipSyncBypass,
  type IdleLipSyncBypass,
} from "./idleLipSyncBypass";

export interface AvatarRuntimeInstance {
  HEAPU8: Uint8Array;
  _clearAudio(): void;
  _free(pointer: number): void;
  _malloc(bytes: number): number;
  _processSecret(pointer: number): void;
  _setAudioBuffer(pointer: number, byteLength: number, index: number): void;
  stringToUTF8(value: string, pointer: number, maxBytes: number): void;
}

declare global {
  interface Window {
    characterVideo?: HTMLVideoElement;
    createQtAppInstance?: (options: {
      locateFile(path: string): string;
      onRuntimeInitialized(): void;
      wasmBinary?: ArrayBuffer;
    }) => Promise<AvatarRuntimeInstance>;
  }
}

export class AvatarRuntime {
  private chunkIndex = 0;
  private readonly instance: AvatarRuntimeInstance;
  private readonly idleLipSyncBypass: IdleLipSyncBypass | null;
  private readonly frameSyncMarkerRepair: FrameSyncMarkerRepair | null;
  private videoObjectUrl = "";
  private stopAwaitingGesture: (() => void) | null = null;
  private stopWatchingVideo: (() => void) | undefined;

  private constructor(
    instance: AvatarRuntimeInstance,
    idleLipSyncBypass: IdleLipSyncBypass | null,
    frameSyncMarkerRepair: FrameSyncMarkerRepair | null,
  ) {
    this.instance = instance;
    this.idleLipSyncBypass = idleLipSyncBypass;
    this.frameSyncMarkerRepair = frameSyncMarkerRepair;
  }

  static async create(assets: AvatarAssets): Promise<AvatarRuntime> {
    await loadRuntimeScriptFrom(assets);
    const idleLipSyncBypass = installIdleLipSyncBypass();
    const frameSyncMarkerRepair = installFrameSyncMarkerRepair();
    if (!window.createQtAppInstance) {
      idleLipSyncBypass?.restore();
      frameSyncMarkerRepair?.restore();
      throw new OpenVmanAvatarError(
        "RESOURCE_LOAD_FAILED",
        "Avatar runtime factory is unavailable.",
      );
    }
    try {
      const instance = await window.createQtAppInstance({
        // 已經拿到的 wasm 直接交給 runtime，不必再下載；locateFile 只是保底。
        locateFile: (path) => path.endsWith(".wasm") ? assets.runtimeWasmUrl : path,
        onRuntimeInitialized() {},
        wasmBinary: assets.runtimeWasm,
      });
      return new AvatarRuntime(instance, idleLipSyncBypass, frameSyncMarkerRepair);
    } catch (error) {
      idleLipSyncBypass?.restore();
      frameSyncMarkerRepair?.restore();
      throw error;
    }
  }

  /** *onPlayable* runs once the video proved usable: right away, or after the tap it waits for. */
  async loadCharacter(assets: AvatarAssets, onPlayable: () => void = () => {}): Promise<void> {
    const payload = assets.characterData;
    const text = isGzip(payload)
      ? inflate(payload, { to: "string" })
      : new TextDecoder().decode(payload);
    const encoded = new TextEncoder().encode(text);
    const pointer = this.instance._malloc(encoded.length + 1);
    try {
      this.instance.stringToUTF8(text, pointer, encoded.length + 1);
      this.instance._processSecret(pointer);
    } finally {
      this.instance._free(pointer);
    }

    const video = window.characterVideo;
    if (!video) {
      throw new OpenVmanAvatarError(
        "RESOURCE_LOAD_FAILED",
        "Avatar character video was not created by the runtime.",
      );
    }
    video.loop = true;
    video.muted = true;
    video.playsInline = true;
    if (await this.loadVideoSource(video, assets) === "needs-gesture") {
      // 還沒開始載：等使用者第一次點擊，play() 會一起載入並播放。這份影片在記憶體裡播不了
      // （例如 CSP 不准 blob:）時改用原網址，不能讓使用者點了還是空白。
      this.awaitGesture(video, onPlayable, () => {
        this.releaseVideoUrl();
        video.src = assets.videoUrl;
        video.load();
      });
      return;
    }
    try {
      await video.play();
    } catch (error) {
      if (!isAutoplayBlocked(error)) {
        throw new OpenVmanAvatarError(
          "RESOURCE_LOAD_FAILED",
          `Avatar character video could not start: ${errorMessage(error)}.`,
        );
      }
      // 影片已經載好，只是瀏覽器不准自己播（iOS 省電模式、還沒互動過）：不讓 init() 失敗，
      // 停在第一格，等使用者第一次點擊或按鍵再播。
      this.awaitGesture(video);
    }
    onPlayable();
  }

  /** True while the character video waits for a tap or key press to play (or even to load). */
  get videoAwaitingGesture(): boolean {
    return this.stopAwaitingGesture !== null;
  }

  private async loadVideoSource(
    video: HTMLVideoElement,
    assets: AvatarAssets,
  ): Promise<VideoLoadResult> {
    // 每一次嘗試的結果都帶進最後的錯誤訊息；只留最後一次的話，看不出前面為什麼失敗。
    const failures: string[] = [];
    const first = await this.tryBlobVideo(video, assets.video, "memory", failures);
    if (first) return first;
    const stored = assets.storedVideo;
    if (stored && !blobVideoBlocked()) {
      // 存在瀏覽器的那份播不了：重新下載一份試試。新的播得了才表示是存檔壞了，這時才清掉，
      // 下次開頁換成新存的；新的也播不了就是這個頁面不准 blob:（CSP），存檔留著並記下來，
      // 之後直接走原網址，不必每次多下載一次。
      const fresh = await stored.download().catch(() => null);
      const retried = fresh && await this.tryBlobVideo(video, fresh, "download", failures);
      if (retried) {
        if (retried === "ready") void stored.forget();
        return retried;
      }
      if (fresh) rememberBlobVideoBlocked();
    }
    // 頁面的 CSP（media-src）不允許 blob: 時改從原網址播（這時離線就播不到）。
    try {
      return await loadVideo(video, assets.videoUrl, VIDEO_URL_TIMEOUT_MS);
    } catch (error) {
      throw new OpenVmanAvatarError(
        "RESOURCE_LOAD_FAILED",
        [errorMessage(error), ...failures].join(" "),
      );
    }
  }

  private async tryBlobVideo(
    video: HTMLVideoElement,
    blob: Blob,
    label: string,
    failures: string[],
  ): Promise<VideoLoadResult | null> {
    this.releaseVideoUrl();
    this.videoObjectUrl = URL.createObjectURL(blob);
    try {
      return await loadVideo(video, this.videoObjectUrl, VIDEO_BLOB_TIMEOUT_MS);
    } catch (error) {
      failures.push(`[${label}] ${errorMessage(error)}`);
      this.releaseVideoUrl();
      return null;
    }
  }

  private releaseVideoUrl(): void {
    if (this.videoObjectUrl) URL.revokeObjectURL(this.videoObjectUrl);
    this.videoObjectUrl = "";
  }

  private awaitGesture(
    video: HTMLVideoElement,
    onPlaying: () => void = () => {},
    useFallbackSource?: () => void,
  ): void {
    const stop = AvatarRuntime.retryPlayback(video, () => {
      this.stopAwaitingGesture = null;
      onPlaying();
    }, useFallbackSource);
    this.stopAwaitingGesture = () => {
      stop();
      this.stopAwaitingGesture = null;
    };
  }

  /** Plays *video* on the next tap or key press; the returned function stops waiting. */
  static retryPlayback(
    video: HTMLVideoElement,
    onPlaying: () => void,
    useFallbackSource?: () => void,
  ): () => void {
    const windows = gestureWindows();
    let waiting = true;
    const stop = (): void => {
      waiting = false;
      for (const target of windows) {
        for (const type of GESTURE_EVENTS) target.removeEventListener(type, play, { capture: true });
      }
    };
    const play = (): void => {
      void video.play().then(() => {
        if (!waiting) return;
        stop();
        onPlaying();
      }).catch((error: unknown) => {
        // AbortError 是換來源時中斷的那次 play()，不是影片壞了。
        if (isAutoplayBlocked(error) || (error as { name?: unknown } | null)?.name === "AbortError") return;
        const fallback = useFallbackSource;
        useFallbackSource = undefined;
        if (!fallback || !waiting) return;
        fallback();
        play();
      });
    };
    // iOS 只認手勢處理函式裡「同步」呼叫的 play()，所以在事件裡直接呼叫。
    for (const target of windows) {
      for (const type of GESTURE_EVENTS) {
        target.addEventListener(type, play, { capture: true, passive: true });
      }
    }
    return stop;
  }

  clearAudio(): void {
    this.instance._clearAudio();
    this.chunkIndex = 0;
  }

  beginSpeaking(): void {
    this.idleLipSyncBypass?.beginSpeaking();
  }

  endSpeaking(): void {
    this.idleLipSyncBypass?.endSpeaking();
  }

  resetSpeaking(): void {
    this.idleLipSyncBypass?.resetSpeaking();
  }

  /**
   * Stops pasting the mouth when the WebGL mouth canvas loses its context.
   * The closed runtime cannot rebuild its GL objects and only one runtime may
   * exist per page, so lip sync stays off until the page reloads.
   */
  watchGlContext(onLost: () => void): () => void {
    const canvas = document.getElementById("canvas_gl");
    if (!canvas) return () => {};
    const handleLost = (event: Event): void => {
      event.preventDefault();
      this.idleLipSyncBypass?.suppressPatches();
      onLost();
    };
    canvas.addEventListener("webglcontextlost", handleLost);
    return () => canvas.removeEventListener("webglcontextlost", handleLost);
  }

  watchVideo(
    onStall: (state: { paused: boolean; readyState: number }) => void,
    timers = window,
    now = () => performance.now(),
  ): void {
    const video = window.characterVideo;
    if (!video) return;
    this.stopWatchingVideo?.();
    this.stopWatchingVideo = AvatarRuntime.monitorVideo(
      video, () => !this.videoAwaitingGesture && window.characterVideo === video,
      onStall, timers, now,
    );
  }

  static monitorVideo(
    video: HTMLVideoElement,
    active: () => boolean,
    onStall: (state: { paused: boolean; readyState: number }) => void,
    timers = window,
    now = () => performance.now(),
  ): () => void {
    let lastTime: number | undefined;
    let lastProgressAt = 0;
    let attempted = false;
    let reported = false;
    const eligible = () => document.visibilityState === "visible" && active();
    const recoverPaused = (): void => {
      if (!eligible() || !video.paused || attempted) return;
      attempted = true;
      try { void video.play().catch(() => {}); } catch { /* Report if the clock stays still. */ }
    };
    const tick = (): void => {
      if (!eligible()) {
        lastTime = undefined;
        attempted = false;
        reported = false;
        return;
      }
      const at = now();
      if (lastTime !== video.currentTime) {
        if (lastTime !== undefined) attempted = false;
        lastTime = video.currentTime;
        lastProgressAt = at;
        reported = false;
      }
      recoverPaused();
      if (!reported && at - lastProgressAt >= 2000) {
        reported = true;
        onStall({ paused: video.paused, readyState: video.readyState });
      }
    };
    const visibilityChanged = (): void => {
      lastTime = undefined;
      attempted = false;
      reported = false;
      tick();
    };
    video.addEventListener("pause", recoverPaused);
    document.addEventListener("visibilitychange", visibilityChanged);
    const timer = timers.setInterval(tick, 500);
    tick();
    return () => {
      timers.clearInterval(timer);
      video.removeEventListener("pause", recoverPaused);
      document.removeEventListener("visibilitychange", visibilityChanged);
    };
  }

  dispose(): void {
    this.stopWatchingVideo?.();
    this.stopAwaitingGesture?.();
    this.releaseVideoUrl();
    this.idleLipSyncBypass?.resetSpeaking();
    this.idleLipSyncBypass?.restore();
    this.frameSyncMarkerRepair?.restore();
  }

  pushAudio(pcm: Int16Array): void {
    const bytes = new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength);
    const pointer = this.instance._malloc(bytes.length);
    try {
      this.instance.HEAPU8.set(bytes, pointer);
      this.instance._setAudioBuffer(pointer, bytes.length, this.chunkIndex++);
    } finally {
      this.instance._free(pointer);
    }
  }
}

// 本機的 blob 很快就能解碼；卡住多半是 Safari 不肯播這份 blob，不必等滿網路的逾時。
const VIDEO_BLOB_TIMEOUT_MS = 8_000;
const VIDEO_URL_TIMEOUT_MS = 15_000;
// HTMLMediaElement.NETWORK_EMPTY：瀏覽器還沒開始選影片來源。
const NETWORK_EMPTY = 0;
const GESTURE_EVENTS = ["pointerdown", "touchend", "keydown"] as const;

/** "needs-gesture": the browser will not even start loading the video before a tap or key press. */
type VideoLoadResult = "ready" | "needs-gesture";

/**
 * This window and every same-origin window around it. 有些網站把人物放在不接收點擊的
 * 同源 iframe，使用者點的是外層頁面；跨來源的外層讀不到，就只聽到自己這一層。
 */
function gestureWindows(): Window[] {
  const windows: Window[] = [window];
  let current: Window = window;
  try {
    while (current.parent && current.parent !== current && current.parent.document) {
      current = current.parent;
      windows.push(current);
    }
  } catch {
    // 跨來源的外層視窗。
  }
  return windows;
}

const BLOB_VIDEO_BLOCKED_KEY = "openvman-avatar:blob-video-blocked";

function blobVideoBlocked(): boolean {
  try {
    return window.localStorage?.getItem(BLOB_VIDEO_BLOCKED_KEY) === "1";
  } catch {
    return false;
  }
}

function rememberBlobVideoBlocked(): void {
  try {
    window.localStorage?.setItem(BLOB_VIDEO_BLOCKED_KEY, "1");
  } catch {
    // 沒有 localStorage（隱私模式、被封鎖）就每次多試一次，不影響播放。
  }
}

function isAutoplayBlocked(error: unknown): boolean {
  return (error as { name?: unknown } | null)?.name === "NotAllowedError";
}

function isGzip(payload: Uint8Array): boolean {
  return payload.length >= 2 && payload[0] === 0x1f && payload[1] === 0x8b;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function loadVideo(
  video: HTMLVideoElement,
  src: string,
  timeoutMs: number,
): Promise<VideoLoadResult> {
  return new Promise((resolve, reject) => {
    let timeout: number | undefined;
    let playState = "pending";
    const startedAt = Date.now();
    const settle = (finish: () => void): void => {
      window.clearTimeout(timeout);
      video.removeEventListener("canplay", handleCanPlay);
      video.removeEventListener("error", handleError);
      video.removeEventListener("loadeddata", handleCanPlay);
      document.removeEventListener("visibilitychange", armTimeout);
      finish();
    };
    const fail = (reason: string): void => settle(() => reject(new OpenVmanAvatarError(
      "RESOURCE_LOAD_FAILED",
      `Avatar character video ${reason} (readyState=${video.readyState} `
        + `networkState=${video.networkState} play=${playState} `
        + `visibility=${document.visibilityState} elapsedMs=${Date.now() - startedAt}).`,
    )));
    const handleCanPlay = (): void => settle(() => resolve("ready"));
    const handleError = (): void => {
      fail(`failed to load ${src}${video.error?.message ? `: ${video.error.message}` : ""}`);
    };
    // 背景分頁不載影片，計時器也會被凍結：只算頁面看得到的時間，回到前景重新計時。
    const armTimeout = (): void => {
      window.clearTimeout(timeout);
      if (document.visibilityState === "hidden") return;
      timeout = window.setTimeout(() => fail(`timed out while loading ${src}`), timeoutMs);
    };

    video.addEventListener("canplay", handleCanPlay, { once: true });
    video.addEventListener("error", handleError, { once: true });
    video.addEventListener("loadeddata", handleCanPlay, { once: true });
    document.addEventListener("visibilitychange", armTimeout);
    armTimeout();
    video.src = src;
    video.load();

    // iOS 關掉「自動播放影片預覽」時，沒有手勢連載入都不會開始，不會有任何事件（VH-458）；
    // 只有 play() 被拒才看得出來。省電模式也會拒絕 play()，但影片照常載入（networkState
    // 不是 EMPTY），那種情況繼續等影片載好。
    video.play().then(() => { playState = "started"; }, (error: unknown) => {
      playState = (error as { name?: string } | null)?.name ?? "rejected";
      if (isAutoplayBlocked(error) && video.networkState === NETWORK_EMPTY) {
        settle(() => resolve("needs-gesture"));
      }
    });
  });
}

async function loadRuntimeScriptFrom(assets: AvatarAssets): Promise<void> {
  if (window.createQtAppInstance) return;
  const objectUrl = URL.createObjectURL(assets.runtimeScript);
  try {
    await loadRuntimeScript(objectUrl);
  } catch {
    // 頁面的 CSP 不允許 blob: 腳本時改從網址載（這時離線就載不到）。
    await loadRuntimeScript(assets.runtimeScriptUrl);
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

async function loadRuntimeScript(src: string): Promise<void> {
  if (window.createQtAppInstance) return;

  await new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.async = true;
    script.dataset.openvmanRuntime = "true";
    // 播放程式有中文；宿主網頁不是 UTF-8 時，沒指定就會照宿主的編碼讀。
    script.charset = "utf-8";
    script.src = src;
    script.onload = () => resolve();
    script.onerror = () => reject(new OpenVmanAvatarError(
      "RESOURCE_LOAD_FAILED",
      `Unable to load ${src}.`,
    ));
    document.body.append(script);
  });
}
