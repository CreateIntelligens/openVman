import { AvatarAudio, DEFAULT_AUDIO_LEAD_MS } from "./audio";
import { clearAssetCache } from "./assetCache";
import { knownEngines, loadAvatarAssets, selectAvatarAssets } from "./avatarAssets";
import { AvatarConversation } from "./chat";
import { createAvatarDom, removeAvatarDom } from "./dom";
import { EngineRuntime } from "./engineRuntime";
import { OpenVmanAvatarError, type OpenVmanAvatarErrorCode } from "./errors";
import { AvatarListener } from "./listen";
import { AvatarRuntime } from "./runtime";
import type {
  OpenVmanAvatarCharacter,
  OpenVmanAvatarEventHandler,
  OpenVmanAvatarEventMap,
  OpenVmanAvatarEventType,
  OpenVmanAvatarGlobal,
  OpenVmanAvatarInstance,
  OpenVmanAvatarOptions,
} from "./types";

declare global {
  interface Window {
    OpenVmanAvatar: OpenVmanAvatarGlobal;
  }
}

const scriptUrl = new URL(
  (document.currentScript as HTMLScriptElement | null)?.src ?? window.location.href,
);
const resourceBaseUrl = scriptUrl.origin;
let activeInstance: OpenVmanAvatarInstance | null = null;
let activeInitPromise: Promise<OpenVmanAvatarInstance> | null = null;
let activeSignature = "";
let runtimeDisposed = false;
let nextContainerId = 1;
const containerIds = new WeakMap<HTMLElement, number>();

function containerId(container?: HTMLElement): string {
  if (!container) return "default";
  let id = containerIds.get(container);
  if (!id) {
    id = nextContainerId++;
    containerIds.set(container, id);
  }
  return String(id);
}

function audioLeadMs(value: number | undefined): number {
  if (value === undefined) return DEFAULT_AUDIO_LEAD_MS;
  if (!Number.isFinite(value) || value < 0 || value > 2000) {
    throw new OpenVmanAvatarError(
      "INVALID_OPTIONS",
      "audioLeadMs must be a number of milliseconds between 0 and 2000.",
    );
  }
  return value;
}

/** The new engines this site asked for. A name this SDK does not know is skipped, so the original shows instead. */
function wantedEngines(value: unknown): string[] {
  if (value === undefined) return [];
  if (!Array.isArray(value) || value.some((name) => typeof name !== "string")) {
    throw new OpenVmanAvatarError("INVALID_OPTIONS", 'engines must be an array of names, such as ["v2", "gnm"].');
  }
  return [...new Set<string>(value)].sort();
}

function signature(options: OpenVmanAvatarOptions): string {
  return JSON.stringify({
    assetsBaseUrl: options.assetsBaseUrl,
    audioLeadMs: options.audioLeadMs,
    audioOutput: options.audioOutput ?? "speaker",
    cacheAssets: options.cacheAssets ?? true,
    characterId: options.characterId,
    container: containerId(options.container),
    embedKey: options.embedKey,
    engines: wantedEngines(options.engines),
    height: options.height,
    language: options.language,
    personaId: options.personaId,
    position: options.position,
    projectId: options.projectId,
    ttsProvider: options.tts?.provider,
    ttsVoice: options.tts?.voice,
    width: options.width,
    zIndex: options.zIndex,
  });
}

async function init(
  options: OpenVmanAvatarOptions,
): Promise<OpenVmanAvatarInstance> {
  options ??= {};
  if (runtimeDisposed) {
    throw new OpenVmanAvatarError(
      "RUNTIME_DISPOSED",
      "Reload the page before initializing the avatar runtime again.",
    );
  }

  const nextSignature = signature(options);
  if (activeInstance) {
    if (activeSignature === nextSignature) return activeInstance;
    throw new OpenVmanAvatarError(
      "INSTANCE_EXISTS",
      "Only one avatar runtime can exist during a page lifetime.",
    );
  }

  if (activeInitPromise) {
    if (activeSignature === nextSignature) return activeInitPromise;
    throw new OpenVmanAvatarError(
      "INSTANCE_EXISTS",
      "Another avatar runtime is already initializing.",
    );
  }

  activeSignature = nextSignature;
  activeInitPromise = createInstance(options).catch((error) => {
    activeInitPromise = null;
    activeSignature = "";
    throw error;
  });
  return activeInitPromise;
}

async function listCharacters(): Promise<OpenVmanAvatarCharacter[]> {
  let response: Response;
  try {
    response = await fetch(`${resourceBaseUrl}/api/v1/characters`);
  } catch (error) {
    throw new OpenVmanAvatarError(
      "RESOURCE_LOAD_FAILED",
      error instanceof Error ? error.message : String(error),
    );
  }
  if (!response.ok) {
    throw new OpenVmanAvatarError(
      "RESOURCE_LOAD_FAILED",
      `Character list request failed with HTTP ${response.status}.`,
    );
  }
  const body = (await response.json()) as {
    characters?: { char_id: string; label: string }[];
  };
  return (body.characters ?? []).map((character) => ({
    charId: character.char_id,
    label: character.label,
  }));
}

async function createInstance(
  options: OpenVmanAvatarOptions,
): Promise<OpenVmanAvatarInstance> {
  const lead = audioLeadMs(options.audioLeadMs);
  const assetsBaseUrl = new URL(
    options.assetsBaseUrl ?? "/static/characters/",
    `${resourceBaseUrl}/`,
  ).toString().replace(/\/$/, "");
  // 先把檔案都拿到（快取或網路）才建立 runtime：網路失敗時頁面上什麼都還沒建，可以直接再 init()。
  const characterId = options.characterId ?? "000";
  const useCache = options.cacheAssets ?? true;
  const output = options.audioOutput ?? "speaker";
  // 網站沒有開啟新引擎就不去問人物設定，跟只有原版的時候一樣。
  // 新引擎的時鐘是 AudioContext，沒有使用者手勢就不走；silent 正是給沒人點過的視窗用，維持原版。
  const engines = output === "silent" ? [] : knownEngines(wantedEngines(options.engines));
  let assets = await (engines.length === 0
    ? loadAvatarAssets(
      resourceBaseUrl, assetsBaseUrl, characterId, useCache, options.embedKey,
    )
    : selectAvatarAssets(
      resourceBaseUrl, assetsBaseUrl, characterId, engines, useCache, options.embedKey,
    )
  ).catch((error: unknown) => {
    throw error instanceof OpenVmanAvatarError
      ? error
      : new OpenVmanAvatarError(
        "RESOURCE_LOAD_FAILED",
        error instanceof Error ? error.message : String(error),
      );
  });
  let dom = createAvatarDom(options);
  const handlers = new Map<
    OpenVmanAvatarEventType,
    Set<OpenVmanAvatarEventHandler<OpenVmanAvatarEventType>>
  >();
  let destroyed = false;

  const emit = <T extends OpenVmanAvatarEventType>(
    type: T,
    event: OpenVmanAvatarEventMap[T],
  ): void => {
    for (const handler of handlers.get(type) ?? []) handler(event);
  };
  const speakingChanged = (speaking: boolean) => emit("speaking", {
    state: speaking ? "start" : "stop", type: "speaking",
  });
  const stalled = () => emit("error", {
    code: "AUDIO_STALLED",
    message: "The audio playback clock stopped advancing.",
    recoverable: true,
    type: "error",
  });
  let runtime: AvatarRuntime | EngineRuntime | null = null;
  try {
    const engineAssets = "payload" in assets ? assets : null;
    // 宿主網站的 CSP 或舊瀏覽器可能跑不動新引擎；切引擎不能讓原本能用的嵌入頁壞掉。
    const engineFailed = (error: unknown): null => {
      console.warn("[openvman-avatar] The new engine could not start; using the original.", error);
      return null;
    };
    const engine = engineAssets && await EngineRuntime.create(
      resourceBaseUrl, engineAssets.engine, output, speakingChanged,
      (error) => emit("error", {
        code: "AUDIO_PLAYBACK_FAILED", message: error.message, type: "error",
      }),
      stalled,
    ).catch((error: unknown) => {
      // 檔案本身沒問題：先存起來，這個網站下次開頁才不會再整份重抓。
      void engineAssets.saveToCache().catch(() => {});
      return engineFailed(error);
    });
    if (engine && engineAssets) {
      runtime = await engine.loadCharacter(engineAssets).then(() => {
        void engineAssets.saveToCache().catch(() => {});
        return engine;
      }, (error: unknown) => {
        engine.dispose();
        // iOS 要使用者點了才肯載影片：檔案沒壞，照樣存；由原版請使用者點一下。
        if ((error as Error | null)?.name === "VideoNeedsGestureError") {
          void engineAssets.saveToCache().catch(() => {});
        }
        // 原版要一張沒被新引擎用過的畫布。
        removeAvatarDom(dom);
        dom = createAvatarDom(options);
        return engineFailed(error);
      });
    }
    if (!runtime) {
      const original = "payload" in assets
        ? await loadAvatarAssets(
          resourceBaseUrl, assetsBaseUrl, characterId, useCache, options.embedKey,
        )
        : assets;
      assets = original;
      const legacy = await AvatarRuntime.create(original);
      runtime = legacy;
      // 播得出來才存：載不起來的那份不留到下次開頁（存檔失敗只是下次再下載）。
      await legacy.loadCharacter(original, () => void original.saveToCache().catch(() => {}));
    }
  } catch (error) {
    if (runtime) {
      runtime.dispose();
      runtimeDisposed = true;
    }
    removeAvatarDom(dom);
    throw error instanceof OpenVmanAvatarError
      ? error
      : new OpenVmanAvatarError(
        "RESOURCE_LOAD_FAILED",
        error instanceof Error ? error.message : String(error),
      );
  }
  const stopWatchingGl = runtime.watchGlContext(() => {
    emit("error", {
      code: "WEBGL_CONTEXT_LOST",
      message: "The browser dropped the lip-sync canvas; lip sync is off until the page reloads.",
      type: "error",
    });
  });
  runtime.watchVideo((state) => {
    emit("error", {
      code: "VIDEO_STALLED",
      message: "The character video stopped advancing.",
      type: "error",
      ...state,
    });
  });
  const audio = runtime instanceof EngineRuntime
    ? runtime
    : new AvatarAudio(runtime, speakingChanged, output, lead, stalled);

  const runAudio = async (operation: () => Promise<void>): Promise<void> => {
    try {
      await operation();
    } catch (error) {
      const publicError = error instanceof OpenVmanAvatarError
        ? error
        : new OpenVmanAvatarError(
          "AUDIO_PLAYBACK_FAILED",
          error instanceof Error ? error.message : String(error),
        );
      emit("error", {
        code: publicError.code,
        message: publicError.message,
        type: "error",
      });
      throw publicError;
    }
  };

  const conversation = new AvatarConversation(resourceBaseUrl, options, {
    interrupt: () => audio.interrupt(),
    onReply: (text, details) => emit("reply", { text, type: "reply", ...details }),
    onSentence: (index, text) =>
      emit("sentence", { index, text, type: "sentence" }),
    playAudio: (source) => audio.playAudio(source),
    pushPcm: (chunk) => audio.pushPcm(chunk),
    expectSpeech: (text) => audio.expectSpeech(text),
    untilIdle: () => audio.untilIdle(),
  });

  const listener = new AvatarListener(
    resourceBaseUrl, options.embedKey, (state) => emit("listening", { state, type: "listening" }),
  );

  const reported = async <T>(
    fallback: OpenVmanAvatarErrorCode, operation: () => Promise<T>,
  ): Promise<T> => {
    try {
      return await operation();
    } catch (error) {
      const publicError = error instanceof OpenVmanAvatarError
        ? error
        : new OpenVmanAvatarError(
          fallback,
          error instanceof Error ? error.message : String(error),
        );
      emit("error", {
        code: publicError.code,
        message: publicError.message,
        ...(publicError.retryAfterSeconds === undefined
          ? {}
          : { retryAfterSeconds: publicError.retryAfterSeconds }),
        type: "error",
      });
      throw publicError;
    }
  };

  const videoBlockedEvent = {
    code: "AUTOPLAY_BLOCKED",
    message: "The character video starts after a tap or key press on the page.",
    type: "error",
  } as const;
  const instance: OpenVmanAvatarInstance = {
    assetsFromCache: assets.fromCache,
    get videoAwaitingGesture() {
      return runtime.videoAwaitingGesture;
    },
    ask: (text) => reported("CHAT_FAILED", () => {
      // 要開口了就不再錄：麥克風會收到虛擬人自己的聲音，錄到的話也會切斷這次回答。
      listener.cancel();
      return conversation.ask(text);
    }),
    greet: () => reported("CHAT_FAILED", () => {
      listener.cancel();
      return conversation.greet();
    }),
    listen: (listenOptions) => reported("LISTEN_FAILED", async () => {
      if (destroyed) {
        throw new OpenVmanAvatarError("RUNTIME_DISPOSED", "The avatar has been destroyed.");
      }
      conversation.interrupt();
      // 要在使用者的點擊裡先啟用喇叭：文字回來才 ask() 時已經不算使用者操作了。
      void audio.unlock();
      return listener.listen(listenOptions);
    }),
    get listening() {
      return listener.active;
    },
    stopListening() {
      void audio.unlock();
      listener.stop();
    },
    cancelListening() {
      listener.cancel();
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      runtimeDisposed = true;
      listener.cancel();
      conversation.interrupt();
      audio.destroy();
      stopWatchingGl();
      runtime.dispose();
      removeAvatarDom(dom);
      emit("destroyed", { type: "destroyed" });
      handlers.clear();
      activeInstance = null;
    },
    interrupt() {
      // 連同進行中的對話串流與合成一起停，否則回答會繼續到、繼續念。
      conversation.interrupt();
    },
    off(type, handler) {
      handlers.get(type)?.delete(
        handler as OpenVmanAvatarEventHandler<OpenVmanAvatarEventType>,
      );
    },
    on(type, handler) {
      const existing = handlers.get(type) ?? new Set();
      existing.add(
        handler as OpenVmanAvatarEventHandler<OpenVmanAvatarEventType>,
      );
      handlers.set(type, existing);
      if (type === "ready" && !destroyed) {
        queueMicrotask(() => handler({ type: "ready" } as never));
      }
      // init() 時影片被擋下來的話，訂閱 error 的頁面才知道要請使用者點一下。
      if (type === "error" && !destroyed && runtime.videoAwaitingGesture) {
        queueMicrotask(() => {
          if (runtime.videoAwaitingGesture) handler(videoBlockedEvent as never);
        });
      }
    },
    async playAudio(source) {
      listener.cancel();
      await runAudio(() => audio.playAudio(source));
    },
    async pushPcm(chunk) {
      listener.cancel();
      await runAudio(() => audio.pushPcm(chunk));
    },
    async rebuildAudio() {
      if (destroyed || options.audioOutput === "silent") return;
      await runAudio(() => {
        conversation.interrupt();
        return audio.rebuild();
      });
    },
  };

  activeInstance = instance;
  activeInitPromise = null;
  return instance;
}

window.OpenVmanAvatar = Object.freeze({ init, listCharacters, clearAssetCache, resourceBaseUrl });
