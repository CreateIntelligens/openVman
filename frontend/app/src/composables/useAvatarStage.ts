import { computed, onUnmounted, ref } from "vue";
import { browserFamily, reportClientEvent } from "./useClientDiagnostics";
import { useMediaPrompt } from "./useMediaPrompt";
import { useAvatarRenderer } from "./useAvatarRenderer";
import { useOpenVmanAvatarRuntime } from "./useOpenVmanAvatarRuntime";
import { classifyLoadFailure, clearLoadFailures, loadFailureAdvice, recordLoadFailure,
  type LoadFailureType } from "./avatarLoadFailure";
import type { useAvatarBootstrap } from "./useAvatarBootstrap";
import { normalizeMouthEngine, savedSettings, saveSettings, type useSettingsStore } from "../stores/useSettingsStore";
import { mouthEngineFor } from "./useAvatarCatalogCore";
import { isUploadedAvatarBackgroundId, type AvatarBackgroundId,
  type AvatarBackgroundFit } from "../types/avatarBackground";
import { activeAvatarVideo } from "./activeAvatarVideo"
const RENDERER_RETRY_DELAYS_MS = [2000, 4000, 8000];
const RUNTIME_RELOAD_KEY = "openvman.avatar.runtime_reload_at";
const RUNTIME_RELOAD_COOLDOWN_MS = 5 * 60 * 1000;
// 錯誤畫面沒人按重試時（展示機台、大廳螢幕）自己再試的間隔。
const AUTO_RETRY_MS = 60 * 1000;
// 伺服器接了連線卻一直不回應，也當作連不上，錯誤畫面與下一次重試才不會被卡住。
const REACHABLE_TIMEOUT_MS = 5 * 1000;

export function useAvatarStage(
  settings: ReturnType<typeof useSettingsStore>,
  bootstrap: ReturnType<typeof useAvatarBootstrap>,
  getSessionId: () => string | null = () => null,
) {
  const rendererBootstrapState = ref<"loading" | "ready" | "error">("loading");
  const fatalError = ref<{ code: string; message: string } | null>(null);
  const media = useMediaPrompt();
  const clientContext = () => ({ project_id: settings.projectId, session_id: getSessionId() ?? "" });
  let lastFailure: LoadFailureType | null = null;
  const { avatarCatalog, characters, preferSaved, accountDefault,
    addSelectionNotice, stageBackgroundFitStyle,
    PREFERRED_CHARACTER_ID } = bootstrap;
  const stageBackgroundClass = computed(() =>
    isUploadedAvatarBackgroundId(settings.backgroundId)
      ? "stage-background--custom"
      : `stage-background--${settings.backgroundId}`,
  );
  const stageBackgroundStyle = computed<Record<string, string>>(() => {
    const url = settings.backgroundUrl.trim();
    if (
      settings.backgroundId !== "custom" &&
      !isUploadedAvatarBackgroundId(settings.backgroundId)
    ) return {};
    if (url.length === 0) return {};
    return {
      backgroundImage: `url(${JSON.stringify(url)})`,
      ...stageBackgroundFitStyle(settings.backgroundFit),
    };
  });
  const wasm = useAvatarRenderer(useOpenVmanAvatarRuntime(), (charId) =>
    mouthEngineFor((avatarCatalog.characters?.value ?? []).find((character) => character.char_id === charId),
      settings.mouthEngine));
  const rendererDisabled = computed(() =>
    rendererBootstrapState.value !== "ready"
    || !wasm.isReady.value
    || wasm.isLoading.value,
  );
  const rendererErrorMessage = computed(() => wasm.error.value);
  const loadingText = computed(() => {
    if (rendererBootstrapState.value === "error") return "虛擬人載入失敗";
    if (!wasm.isReady.value) return "載入引擎中...";
    if (wasm.isLoading.value) return "切換展示角色中...";
    return "";
  });

  const chatPlaceholder = computed(() => {
    if (!settings.projectId) return "此帳號沒有可使用的知識庫專案";
    if (!wasm.isReady.value) return "正在準備...";
    if (wasm.isLoading.value) return "切換展示角色中...";
    return "輸入問題";
  });

  function showAutoplayPrompt(error?: unknown): void {
    if (activeAvatarVideo()?.paused === false) return;
    if (media.mediaPrompt.value?.kind !== "autoplay") {
      media.show("autoplay", "點一下畫面開始");
    }
    reportClientEvent("autoplay_blocked", {
      ...clientContext(), failure_type: "video_blocked",
      detail: error instanceof Error ? error.message : undefined,
    });
  }

  function autoplayUnlocked(): void {
    if (media.mediaPrompt.value?.kind !== "autoplay") return;
    reportClientEvent("autoplay_unlocked", clientContext());
    media.clear("autoplay");
  }

  function loadCharacter(charId: string, bypassCache = false): Promise<void> {
    media.clear("autoplay");
    return wasm.loadCharacter(charId, undefined, settings.projectId, {
      bypassCache, onPlaybackBlocked: showAutoplayPrompt,
    });
  }

  async function handleCharChange(charId: string): Promise<void> {
    if (!charId) return;
    wasm.clearAudio();
    wasm.resetSpeaking();
    saveSettings({ characterId: charId });
    if (wasm.isReady.value) {
      await loadCharacter(charId);
    }
  }
  /**
   * 換嘴型引擎：同一個人物用另一個引擎重新載入。
   *
   * 同一次套用也換了人物時，設定視窗會先送這個再送換人物：這裡只存選擇，
   * 由換人物那邊載入一次，新人物才會直接用選好的引擎。
   */
  async function handleMouthEngineChange(mouthEngine: string): Promise<void> {
    const characterId = settings.characterId;
    saveSettings({ mouthEngine: normalizeMouthEngine(mouthEngine) });
    await Promise.resolve();
    if (!wasm.isReady.value || !characterId || settings.characterId !== characterId) return;
    wasm.clearAudio();
    wasm.resetSpeaking();
    await loadCharacter(settings.characterId);
  }
  function handleBackgroundChange(
    backgroundId: AvatarBackgroundId,
    backgroundUrl: string,
    backgroundFit: AvatarBackgroundFit,
  ): void {
    saveSettings({ backgroundId, backgroundUrl, backgroundFit });
  }
  function pickInitialCharacter(): string {
    const selected = bootstrap.pickPreferredCharacterId
      ? bootstrap.pickPreferredCharacterId(settings.projectId, characters.value)
      : characters.value[0]?.id ?? "";
    settings.characterId = selected;
    if (!settings.projectId) {
      const preferred = preferSaved(
        savedSettings().characterId,
        (id) => characters.value.some((character) => character.id === id),
        accountDefault("character_id", PREFERRED_CHARACTER_ID),
      );
      if (selected && selected !== preferred && !characters.value.some((character) => character.id === preferred)) {
        addSelectionNotice(`預設人物 ${preferred} 未獲授權，已改用 ${selected}。`);
      }
    } else if (!selected) {
      addSelectionNotice("目前帳號沒有可使用的虛擬人物。");
    }
    return selected;
  }

  class NoCharacterError extends Error {}

  // 開場偶爾載不到（腳本、WASM 或角色資料暫時失敗），以前只能整頁重新整理。
  // 先自己退避重試；仍失敗且連引擎都沒起來時，整頁重新載入一次（引擎每頁只能
  // 建一次，這是唯一確定救得回來的方式），之後才顯示錯誤讓使用者按重試。
  let bootstrapRun = 0;
  let unmounted = false;
  let recoveryTimer: ReturnType<typeof setTimeout> | undefined;
  onUnmounted(() => {
    unmounted = true;
    bootstrapRun += 1;
    clearTimeout(recoveryTimer);
  });

  async function bootstrapOnce(run: number, projectReady: Promise<unknown> | undefined, bypassCache: boolean): Promise<void> {
    // 等專案決定再挑人物：專案還沒回來時拿不分專案的清單挑，會載到帳號預設，
    // 之後專案偏好與專案預設改了設定值卻沒人重新載入，舞台跟選單對不上。
    await Promise.all([
      wasm.initWasm(() => reportClientEvent("reload", clientContext())),
      // 專案資料失敗時照舊用不分專案的清單，不要每次重試都卡在同一個失敗上。
      (projectReady ?? Promise.resolve()).catch(() => undefined),
    ]);
    // 等引擎時舞台可能已經換掉：舊的這一輪不能再去載人物，會蓋掉新舞台正在載的。
    if (run !== bootstrapRun) return;
    await avatarCatalog.load(settings.projectId || undefined);
    if (run !== bootstrapRun) return;
    if (avatarCatalog.error.value) {
      // 清單暫時載不到：不拿空清單去挑人物（會把選擇當成失效），看錯誤畫面按重試。
      throw new Error(avatarCatalog.error.value);
    }
    const characterId = pickInitialCharacter();
    if (!characterId) throw new NoCharacterError("帳號沒有可使用的虛擬人物");
    await loadCharacter(characterId, bypassCache);
  }

  function reloadForRuntime(attempt: number): void {
    try {
      window.sessionStorage.setItem(RUNTIME_RELOAD_KEY, String(Date.now()));
    } catch {
      // 記不住也照樣重新載入：走到這裡的都已經確認過間隔，或是使用者自己按的。
    }
    reportClientEvent("reload", { ...clientContext(), failure_type: lastFailure ?? "", attempt });
    window.location.reload();
  }

  /** 斷網或伺服器沒回應時重新載入，頁面會變成瀏覽器的錯誤畫面，之後就沒有人能再重試。 */
  async function pageReachable(): Promise<boolean> {
    // 不用 AbortSignal.timeout：iOS 15 等舊瀏覽器沒有，會每次都被當成連不上。
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), REACHABLE_TIMEOUT_MS);
    try {
      return (await fetch(window.location.href, {
        method: "HEAD", cache: "no-store", signal: abort.signal,
      })).ok;
    } catch {
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  async function reloadOnceForRuntime(run: number, attempt: number): Promise<boolean> {
    if (typeof window === "undefined") return false;
    try {
      const last = Number(window.sessionStorage.getItem(RUNTIME_RELOAD_KEY) ?? 0);
      if (Date.now() - last < RUNTIME_RELOAD_COOLDOWN_MS) return false;
      if (!await pageReachable() || run !== bootstrapRun) return false;
      // 先確認寫得進去：記不住重新載入過就不冒險，免得無限重新整理。
      window.sessionStorage.setItem(RUNTIME_RELOAD_KEY, String(Date.now()));
    } catch {
      return false;
    }
    reloadForRuntime(attempt);
    return true;
  }

  /** 停在錯誤畫面時自己再試：引擎壞了要整頁重來，其他失敗（後端重啟、斷網）重跑開場就好。 */
  function scheduleRecovery(engineBroken: boolean, attempt: number, delay = engineBroken
    ? RUNTIME_RELOAD_COOLDOWN_MS : AUTO_RETRY_MS): void {
    const run = bootstrapRun;
    recoveryTimer = setTimeout(async () => {
      if (!engineBroken) {
        void bootstrapRenderer(undefined, true);
        return;
      }
      const reachable = await pageReachable();
      if (run !== bootstrapRun) return;
      if (reachable) reloadForRuntime(attempt);
      else scheduleRecovery(engineBroken, attempt, AUTO_RETRY_MS);
    }, delay);
  }

  async function bootstrapRenderer(projectReady?: Promise<unknown>, manualRetry = false): Promise<void> {
    // 登入過期時舊舞台已經卸載，它的開場流程可能這時才輪到；不能跟新舞台搶同一個引擎。
    if (unmounted) return;
    clearTimeout(recoveryTimer);
    if (manualRetry && lastFailure === "engine") {
      reloadForRuntime(1);
      return;
    }
    const run = ++bootstrapRun;
    rendererBootstrapState.value = "loading";
    for (let index = 0; ; index += 1) {
      const attempt = index + Number(manualRetry);
      if (attempt > 0) {
        reportClientEvent("load_retry", { ...clientContext(), failure_type: lastFailure ?? "", attempt });
      }
      try {
        await bootstrapOnce(run, projectReady, attempt > 0 && lastFailure === "character_data");
        if (run !== bootstrapRun) return;
        lastFailure = null;
        clearLoadFailures();
        if (fatalError.value?.code === "AVATAR_RENDERER") fatalError.value = null;
        rendererBootstrapState.value = "ready";
        return;
      } catch (error) {
        if (run !== bootstrapRun) return;
        lastFailure = classifyLoadFailure(error);
        const failures = recordLoadFailure();
        reportClientEvent("load_failed", {
          ...clientContext(), failure_type: lastFailure, attempt,
          detail: error instanceof Error ? error.message : String(error),
        });
        const engineBroken = lastFailure === "engine";
        // 引擎壞了，同一頁重試幾次都一樣，直接重新載入。
        const delay = engineBroken ? undefined : RENDERER_RETRY_DELAYS_MS[index];
        if (delay !== undefined && !(error instanceof NoCharacterError)) {
          console.warn("[App] avatar renderer bootstrap failed, retrying:", error);
          await new Promise((resolve) => setTimeout(resolve, delay));
          if (run !== bootstrapRun) return;
          continue;
        }
        if ((engineBroken || !wasm.isReady.value) && await reloadOnceForRuntime(run, attempt)) return;
        if (run !== bootstrapRun) return;
        rendererBootstrapState.value = "error";
        console.error("[App] avatar renderer bootstrap failed:", error);
        const advice = loadFailureAdvice(browserFamily(), failures);
        const message = advice ? `虛擬人載入失敗，請重試。\n${advice}` : "虛擬人載入失敗，請檢查網路後重試。";
        fatalError.value = {
          code: "AVATAR_RENDERER",
          message: engineBroken
            ? "瀏覽器目前畫不出虛擬人，稍後會自動再試。\n也可以先關掉其他分頁，再按重試。"
            : message,
        };
        // 帳號沒有人物可用，再試也不會有。
        if (!(error instanceof NoCharacterError)) scheduleRecovery(engineBroken, attempt);
        return;
      }
    }
  }

  /** 專案切換後設定值換了人物，舞台跟著載入；開場與手動切換各自處理。 */
  function syncCharacter(): void {
    const charId = settings.characterId;
    if (
      rendererBootstrapState.value !== "ready"
      || !wasm.isReady.value
      || !charId
      || (wasm.currentCharId.value === charId && wasm.currentProjectId.value === settings.projectId)
    ) return;
    wasm.clearAudio();
    wasm.resetSpeaking();
    void loadCharacter(charId).catch(() => {
      // 錯誤已記在 wasm.error，舞台會顯示；這裡不重複處理。
    });
  }

  return { wasm, fatalError, rendererBootstrapState, rendererDisabled, rendererErrorMessage, loadingText, chatPlaceholder, stageBackgroundClass, stageBackgroundStyle, handleCharChange, handleMouthEngineChange, handleBackgroundChange, bootstrapRenderer, syncCharacter, media, showAutoplayPrompt, autoplayUnlocked };
}
