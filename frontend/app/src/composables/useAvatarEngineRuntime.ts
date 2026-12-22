/**
 * The experimental mouth engine (frontend/shared/avatar-engine), used only for
 * characters an admin switched to it. The original runtime stays the default and
 * is untouched; this module is loaded on demand so a page with only original
 * characters never downloads the engine.
 *
 * The engine owns its own AudioContext and plays the PCM it animates, so a
 * conversation hands it the reply audio through `engineAudio()` instead of the
 * generic scheduler. Motion-profile characters always stay on the original runtime.
 * Its own video is created here; useAvatarRenderer points window.characterVideo
 * at it while it is on screen, so autoplay and stall recovery follow the visible video.
 */
import { readonly, ref } from "vue";

import type { AvatarEngine } from "../../../shared/avatar-engine/index.mjs";
import { isPlaybackBlocked } from "./mediaPlayback";

export const ENGINE_CANVAS_ID = "canvas_engine";
const CHARACTER_ASSETS_BASE = "/static/characters";
const ENGINE_BASE_URL = "/avatar-engine/";

export interface EngineAudio {
  pushAudio(pcm: Int16Array): Promise<void>;
  finishAudio(): Promise<void>;
  prepareAudio(): Promise<void>;
  clearAudio(): void;
  subscribePlayback(listener: (state: string) => void): () => void;
  audioContext(): AudioContext;
  /** Seconds of accepted audio not heard yet. */
  bufferedSeconds(): number;
}

interface EngineLoadOptions {
  onPlaybackBlocked?: (error: unknown) => void;
}

let instance: AvatarEngine | null = null;
let initPromise: Promise<AvatarEngine> | null = null;
let latestLoad = 0;
let loadAbort: AbortController | null = null;
const isReady = ref(false);
const isLoading = ref(false);
const error = ref<string | null>(null);
const currentCharId = ref<string | null>(null);
const currentProjectId = ref<string | null>(null);
const playbackListeners = new Set<(state: string) => void>();

async function init(): Promise<AvatarEngine> {
  if (instance) return instance;
  if (!initPromise) {
    initPromise = (async () => {
      const canvas = document.getElementById(ENGINE_CANVAS_ID) as HTMLCanvasElement | null;
      if (!canvas) throw new Error("實驗嘴型畫布尚未就緒");
      const { AvatarEngine } = await import("../../../shared/avatar-engine/index.mjs");
      const video = document.createElement("video");
      video.hidden = true;
      video.playsInline = true;
      video.loop = true;
      document.body.appendChild(video);
      try {
        const engine = await AvatarEngine.create({
          canvas,
          video,
          runtimeBaseUrl: ENGINE_BASE_URL,
          onError: (failure) => {
            error.value = failure.message;
          },
        });
        engine.subscribe((state) => {
          for (const listener of playbackListeners) listener(state);
        });
        instance = engine;
        isReady.value = true;
        return engine;
      } catch (failure) {
        video.remove();
        throw failure;
      }
    })().catch((failure) => {
      initPromise = null;
      error.value = failure instanceof Error ? failure.message : String(failure);
      throw failure;
    });
  }
  return initPromise;
}

async function loadCharacter(
  charId: string,
  projectId: string | undefined,
  options: EngineLoadOptions = {},
): Promise<void> {
  const revision = ++latestLoad;
  loadAbort?.abort();
  loadAbort = new AbortController();
  const signal = loadAbort.signal;
  isLoading.value = true;
  error.value = null;
  try {
    const engine = await init();
    if (revision !== latestLoad) return;
    try {
      await engine.loadCharacter(`${CHARACTER_ASSETS_BASE}/${encodeURIComponent(charId)}`, { signal });
    } catch (failure) {
      if (!isPlaybackBlocked(failure)) throw failure;
      // 自動播放被擋：人物已載好，等使用者點一下畫面再播。
      options.onPlaybackBlocked?.(failure);
    }
    if (revision !== latestLoad) return;
    currentCharId.value = charId;
    currentProjectId.value = projectId ?? null;
  } catch (failure) {
    if (revision !== latestLoad || signal.aborted) return;
    error.value = failure instanceof Error ? failure.message : String(failure);
    throw failure;
  } finally {
    if (revision === latestLoad) isLoading.value = false;
  }
}

/** Stop speaking and the video while another engine is on screen. */
function suspend(): void {
  latestLoad++;
  loadAbort?.abort();
  loadAbort = null;
  isLoading.value = false;
  instance?.stop();
  instance?.video.pause();
  currentCharId.value = null;
  currentProjectId.value = null;
}

function video(): HTMLVideoElement | null {
  return instance?.video ?? null;
}

const engineAudio: EngineAudio = {
  pushAudio: (pcm) => {
    if (!instance) return Promise.reject(new Error("實驗嘴型引擎尚未初始化"));
    return instance.appendPcm(pcm);
  },
  finishAudio: () => instance?.finishAudio() ?? Promise.resolve(),
  prepareAudio: () => instance?.prepare() ?? Promise.resolve(),
  clearAudio: () => instance?.stop(),
  subscribePlayback: (listener) => {
    playbackListeners.add(listener);
    return () => playbackListeners.delete(listener);
  },
  bufferedSeconds: () => instance?.bufferedSeconds ?? 0,
  audioContext: () => {
    if (!instance) throw new Error("實驗嘴型引擎尚未初始化");
    return instance.audioContext;
  },
};

function dispose(): void {
  suspend();
  instance?.dispose();
  instance?.video.remove();
  instance = null;
  initPromise = null;
  isReady.value = false;
}

export function useAvatarEngineRuntime() {
  return {
    isReady: readonly(isReady),
    isLoading: readonly(isLoading),
    error: readonly(error),
    currentCharId: readonly(currentCharId),
    currentProjectId: readonly(currentProjectId),
    loadCharacter,
    suspend,
    video,
    engineAudio,
    dispose,
  };
}
