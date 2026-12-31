import { computed, ref, onUnmounted, watch, type Ref } from "vue";
import { createAvatarMotionAudioGate, resolveAvatarMotionIntent } from "./avatarMotionAudio";
import { isPlaybackBlocked, playAvatarVideo, unlockMediaInGesture } from "./mediaPlayback";
import { useAudioPlayer } from "./useAudioPlayer";
import { useAudioStallWatch, type QuestionArgs } from "./useAudioStallWatch";
import {
  DEFAULT_TEXT_CHAT_STREAM_ENDPOINT,
  useAvatarChat,
  type SendMessageResult,
  type UtteranceContext,
} from "./useAvatarChat";
import { createReplySpeech } from "./replySpeech";
import { reportClientEvent } from "./useClientDiagnostics";
import { useTtsStreamer, type TtsProvider } from "./useTtsStreamer";
import { useTypewriter } from "./useTypewriter";
import type { useAvatarStage } from "./useAvatarStage";
import { TAIWANESE_ROUTE, type useLanguageRoutes } from "./useLanguageRoutes";
import type { useTurnTiming } from "./useTurnTiming";
import type { useSettingsStore } from "../stores/useSettingsStore";
import type StatusToast from "../components/StatusToast.vue";
import { serverErrorText } from "../utils/serverErrorText";
import { activeLockedLanguage, choosesTaiwanese } from "../types/lockedLanguage";
import type { Greeting } from "./greeting";
import { speechStartLeadMs } from "../../../shared/avatar/speechStartLead";
import { activeAvatarVideo } from "./activeAvatarVideo"

interface ConversationOptions {
  settings: ReturnType<typeof useSettingsStore>;
  stage: ReturnType<typeof useAvatarStage>;
  languageRoutes: ReturnType<typeof useLanguageRoutes>;
  turnTiming: ReturnType<typeof useTurnTiming>;
  ttsProviders: Ref<TtsProvider[]>;
  statusToastRef: Ref<InstanceType<typeof StatusToast> | null>;
  fetchPersonas: (projectId: string, options: { syncSelected: boolean }) => Promise<void>;
  getProjectDefaultVoice?: () => { provider?: string; voice?: string } | string | null | undefined;
}
// 短回答的起播緩衝下限。11/26 月會 353 題用 200 ms 下限 0 斷音；150 ms 是 SDK 的預設，官方前台不必那麼省。
const SPEECH_START_MIN_LEAD_MS = 200;

export function useAvatarConversation({ settings, stage, languageRoutes, turnTiming, ttsProviders, statusToastRef, fetchPersonas, getProjectDefaultVoice }: ConversationOptions) {
  const { wasm, fatalError, rendererDisabled, bootstrapRenderer } = stage;
  const isStarted = ref(false);
  const isTyping = ref(false);
  const FATAL_ERROR_CODES = new Set(['BRAIN_UNAVAILABLE', 'AUTH_FAILED']);
  // Audio underrun protection: tracks whether final chunk was received
  let isFinalReceived = false;
  let underrunTimer: ReturnType<typeof setTimeout> | null = null;
  let lastQuestion: QuestionArgs | null = null;

  function clearUnderrunTimer(): void {
    if (underrunTimer !== null) {
      clearTimeout(underrunTimer);
      underrunTimer = null;
    }
  }

  function onAudioQueueEmpty(): void {
    clearUnderrunTimer();
    if (!isFinalReceived) {
      // Queue drained before final — start 3s watchdog
      underrunTimer = setTimeout(() => {
        typewriter.flush();
        isTyping.value = false;
        isFinalReceived = false;
      }, 3000);
    } else {
      isFinalReceived = false;
    }
  }
  const audio = useAudioPlayer({
    engineAudio: () => wasm.engineAudio(),
    onPcmChunk: (pcm) => wasm.pushAudio(pcm),
    onPlaybackStart: () => {
      wasm.beginSpeaking();
      turnTiming.playbackStarted();
      audioStall.start(lastQuestion);
    },
    onPlaybackReset: () => {
      audioStall.reset();
      wasm.resetSpeaking();
    },
    onPlaybackEnd: () => {
      audioStall.reset();
      wasm.clearAudio();
      wasm.endSpeaking();
    },
    onQueueEmpty: onAudioQueueEmpty,
  });
  const audioStall = useAudioStallWatch({
    audio,
    media: stage.media,
    report: (event, fields) => reportClientEvent(event, {
      project_id: settings.projectId, session_id: chat.sessionId.value ?? undefined, ...fields,
    }),
    stopResponse: handleStopResponse,
    resend: (...args) => { void handleSend(...args); },
  });
  const motionAudioPreparing = ref(false);
  // 這一段回答開口前要先收著多久（依回答長度，見 speechStartLead）；開口時讀一次就歸零，
  // Live 模式與之後沒設定的聲音不會沿用。
  let speechLeadMs = 0;
  const motionAudio = createAvatarMotionAudioGate<ArrayBuffer | string>({
    enabled: () => wasm.motionEnabled.value,
    playing: () => audio.isPlaying.value,
    prepare: () => wasm.setMotionState("speaking"),
    play: audio.playChunk,
    onPreparing: (pending) => { motionAudioPreparing.value = pending; },
    onError: (error) => console.warn("[motion] Speaking handoff failed; continuing audio:", error),
    lead: () => {
      const lead = speechLeadMs;
      speechLeadMs = 0;
      return lead;
    },
  });

  const typewriter = useTypewriter({
    onBegin: () => {
      isTyping.value = true;
      chat.beginAssistantMessage();
    },
    onChar: (char) => {
      chat.appendAssistantText(char);
    },
    onDone: () => {
      isTyping.value = false;
    },
  });

  // pendingText：正在合成的那一段文字，第一段聲音出來時才交給打字機。
  let pendingText = "";
  // 這一輪的字幕氣泡已經開了：後面的句子接在同一個氣泡後面。
  let subtitleStarted = false;
  let streamedText = "";
  let replySpeakOptions: ReturnType<typeof languageRoutesSpeakOptions> | undefined;
  // 回答的句子已經開始到、TTS 還沒出第一段聲音（等整段回答、再等合成約 1 秒）：
  // 這段空檔也算在回答，否則講完自動恢復收音會在開口前就打開麥克風，收到虛擬人自己的聲音。
  const ttsPending = ref(false);
  const spokenReply = ref("");

  const ttsStreamer = useTtsStreamer({
    ttsProviders: () => ttsProviders.value,
    getProjectDefaultVoice,
    onFirstAudio: () => {
      turnTiming.mark("first_audio");
      ttsPending.value = false;
      showSubtitle(pendingText);
      pendingText = "";
    },
    onPcmChunk: (pcm) => {
      // 聲音又來了：句與句之間的短暫斷音不算卡住，取消欠載看門狗。
      clearUnderrunTimer();
      const copy = new Int16Array(pcm);
      void motionAudio.play(copy.buffer);
    },
    // TTS 下載完不代表播完：這時把字幕倒完，長回覆會在講到一半時整段跳出來。
    // 打字機（約 22 字／秒）本來就比語音快，讓它自己跑完；出錯、停止播放才一次顯示。
    onEnd: () => {},
    onError: (err) => {
      ttsPending.value = false;
      console.error("[TTS] stream error:", err);
      turnTiming.finish("error");
      // 這段念不出來也要讓字看得到。
      showSubtitle(pendingText);
      pendingText = "";
      typewriter.flush();
      isTyping.value = false;
    },
    onFallback: (fallback) => {
      statusToastRef.value?.show(fallback.message);
      if (fallback.reason === "project_scope_forbidden" && replySpeakOptions) {
        if (fallback.provider) replySpeakOptions.provider = fallback.provider;
        if (fallback.voice) replySpeakOptions.voice = fallback.voice;
      }
    },
  });
  function showSubtitle(text: string): void {
    if (!text) return;
    if (!subtitleStarted) {
      subtitleStarted = true;
      typewriter.start(text);
      return;
    }
    isTyping.value = true;
    typewriter.append(text);
  }

  const replySpeech = createReplySpeech({
    speak: (segment) => {
      pendingText = segment;
      speechLeadMs = speechStartLeadMs(segment, SPEECH_START_MIN_LEAD_MS);
      turnTiming.mark("tts_start");
      return ttsStreamer.speak(segment, replySpeakOptions);
    },
    // 合成中、念完的 ttsPending 由 replySpeech 依回合管理：被取消的舊回合晚結束時不會清掉新回合的狀態。
    onWaiting: (waiting) => {
      ttsPending.value = waiting;
    },
  });

  function beginReply(context: UtteranceContext): void {
    audioStall.reset();
    replySpeech.cancel();
    speechLeadMs = 0;
    isFinalReceived = true;
    clearUnderrunTimer();
    audio.resetSchedule();
    pendingText = "";
    subtitleStarted = false;
    streamedText = "";
    spokenReply.value = "";
    replySpeakOptions = languageRoutesSpeakOptions(context.speechLanguage);
  }

  /** 串流到的句子先累積成字幕文字；聲音等整段回答到了才合成（replySpeech.finish）。 */
  function collectSentence(text: string): void {
    streamedText += text;
    spokenReply.value = streamedText;
    replySpeech.collect(text);
  }

  /** 設定選了用台語回答；專案沒開台語就當作沒選。 */
  function repliesInTaiwanese(): boolean {
    return languageRoutes.taiwaneseAvailable.value
      && choosesTaiwanese(window.location.search, settings.lockedLanguage);
  }

  /** TTS 參數：使用者講台語或選了用台語回答（且有台語分流）才換 CosyVoice，後端會再核對一次。 */
  function languageRoutesSpeakOptions(heardLanguage: string | null) {
    const speechLanguage = repliesInTaiwanese() ? TAIWANESE_ROUTE : heardLanguage;
    const { provider, switched } = languageRoutes.ttsProviderFor(
      settings.ttsProvider,
      speechLanguage,
    );
    return {
      provider,
      voice: switched ? "" : settings.ttsVoice,
      reuse: false,
      extraBody: {
        project_id: settings.projectId,
        language_routes: languageRoutes.ttsRoutes(speechLanguage).join(","),
        speech_language: speechLanguage ?? "",
      },
    };
  }

  const chat = useAvatarChat({
    projectId: settings.projectId,
    personaId: settings.personaId,
    mode: settings.voiceMode,
    replyMode: () => settings.replyMode,
    language: () => activeLockedLanguage(settings.lockedLanguage),
    preferredLanguage: () => (repliesInTaiwanese() ? TAIWANESE_ROUTE : ""),
    onAudioChunk: (data) => {
      // Live 模式由 Gemini 直接出聲音，沒有另外的 TTS。
      turnTiming.mark("first_audio");
      return motionAudio.play(data);
    },
    onDisconnect: () => {
      lastQuestion = null;
      isStarted.value = false;
      ttsPending.value = false;
      motionAudio.cancel();
      audio.flush();
    },
    onReconnectExhausted: () => {
      statusToastRef.value?.show(
        "連線重試已達上限，請再次送出訊息以重新連線。",
        { persistent: true },
      );
    },
    onStopAudio: () => {
      turnTiming.interrupted();
      motionAudio.cancel();
      ttsPending.value = false;
      replySpeech.cancel();
      speechLeadMs = 0;
      ttsStreamer.cancel();
      audio.flush();
      wasm.clearAudio();
      typewriter.flush();
      pendingText = "";
      isTyping.value = false;
      clearUnderrunTimer();
      isFinalReceived = false;
    },
    onUtteranceComplete: (fullText, context) => {
      beginReply(context);
      turnTiming.mark("reply_done");
      turnTiming.replyText(fullText);
      streamedText = fullText;
      spokenReply.value = fullText;
      replySpeech.speak(fullText);
    },
    // 逐句串流：句子到就顯示，整段回答到了才念。
    chatStreamEndpoint: DEFAULT_TEXT_CHAT_STREAM_ENDPOINT,
    onReplyStart: (context) => {
      beginReply(context);
      turnTiming.mark("first_sentence");
    },
    onReplySentence: collectSentence,
    onReplyEnd: (fullText) => {
      turnTiming.mark("reply_done");
      turnTiming.replyText(fullText);
      // 念的、字幕打的都是最終回答：模型中途改寫時，收回的句子不在 fullText 裡。
      // 字幕在第一段聲音出來時才開始打（pendingText），跟聲音同步。
      spokenReply.value = fullText.trim() ? fullText : streamedText;
      replySpeech.finish(fullText);
    },
    onServerError: (code, message, retryAfterMs) => {
      turnTiming.finish("error");
      ttsPending.value = false;
      if (code === 'RATE_LIMITED' && typeof retryAfterMs === 'number' && retryAfterMs > 0) {
        statusToastRef.value?.showCountdown('已達上限，請等待', retryAfterMs);
        return;
      }
      if (code === 'SESSION_EXPIRED') {
        chat.setProject(settings.projectId);
        chat.setPersona(settings.personaId);
        chat.reinit(settings.personaId);
      } else if (FATAL_ERROR_CODES.has(code)) {
        console.warn(`[chat] ${code}: ${message}`);
        fatalError.value = { code, message: serverErrorText(code, message) };
      } else {
        console.warn(`[chat] ${code}: ${message}`);
        statusToastRef.value?.show(serverErrorText(code, message, retryAfterMs), { persistent: false });
      }
    },
    onGatewayStatus: (plugin, status, message) => {
      if (!message) console.warn(`[gateway] ${plugin} → ${status}`);
      const text = message || "部分功能暫時無法使用，其他功能照常。";
      statusToastRef.value?.show(text, { persistent: status === 'degraded' });
    },
  });
  // 虛擬人在出聲（合成中、播放中或字幕還在跑）：麥克風只在這時關，免得收到自己的聲音。
  // 標準模式回覆一到 state 就回 IDLE，聲音還在播，所以要一併看播放與打字機。
  const avatarSpeaking = computed(() =>
    chat.state.value === "SPEAKING"
    || isTyping.value
    || ttsPending.value
    || audio.isPlaying.value,
  );
  // 在想或在出聲：這時送出鈕變成「停止」，Esc 也能停。
  const avatarResponding = computed(() =>
    chat.state.value === "THINKING" || avatarSpeaking.value,
  );
  watch([
    () => chat.state.value, () => audio.isPlaying.value, ttsPending,
    motionAudioPreparing, () => wasm.motionEnabled.value,
  ], () => {
    if (!wasm.motionEnabled.value) return;
    const intent = resolveAvatarMotionIntent({
      playing: audio.isPlaying.value, preparing: motionAudioPreparing.value,
      thinking: chat.state.value === "THINKING", ttsPending: ttsPending.value,
    });
    void wasm.setMotionState(intent).catch((error) => console.warn("[motion] State change failed:", error));
  }, { immediate: true });

  function handleStopResponse(): void {
    audioStall.reset();
    lastQuestion = null;
    motionAudio.cancel();
    chat.interrupt();
  }

  const canSend = computed(() =>
    !rendererDisabled.value
    && Boolean(settings.projectId)
    && chat.state.value !== "CONNECTING"
    && chat.state.value !== "RECONNECTING",
  );
  interface ComposerSendResult {
    accepted: boolean;
    message?: string;
  }

  /**
   * 訪客模式的「點一下開始」：瀏覽器要使用者先點過才肯出聲，趁這一下解鎖音訊並先連線，
   * 第一句話就不用等連線。失敗不擋畫面，送第一句時會再試一次。
   */
  /**
   * 人設開場白：走跟回答一樣的字幕、TTS 與嘴型，但不經過聊天請求，不進對話紀錄。
   * 有 voice 就用它合成；沒有就用目前設定的聲音。
   */
  async function playGreeting(greeting: Greeting): Promise<void> {
    try {
      await audio.resumeContext();
    } catch {
      // 瀏覽器還沒允許出聲時照樣顯示字幕，聲音等使用者互動後的下一句。
    }
    lastQuestion = null;
    beginReply({ source: "text", speechLanguage: null });
    chat.beginLocalPlayback();
    if (greeting.voice && replySpeakOptions) replySpeakOptions.voice = greeting.voice;
    if (replySpeakOptions) replySpeakOptions.reuse = true;
    streamedText = greeting.text;
    spokenReply.value = greeting.text;
    replySpeech.speak(greeting.text);
  }

  const stopPromptTap = stage.media.onTap((kind) => {
    if (kind === "autoplay") {
      void unlockMediaInGesture(audio, undefined, stage.autoplayUnlocked)
        .catch((error) => console.warn("[App] media unlock failed:", error));
    }
  });
  let startPlaybackCheck: ReturnType<typeof setTimeout> | undefined;

  async function handleStart(): Promise<boolean> {
    try {
      const resumed = unlockMediaInGesture(audio, undefined, stage.autoplayUnlocked);
      clearTimeout(startPlaybackCheck);
      startPlaybackCheck = setTimeout(() => {
        if (activeAvatarVideo()?.paused) stage.showAutoplayPrompt();
      }, 1000);
      await resumed;
      if (!isStarted.value || !chat.sessionId.value) {
        await chat.connect();
        isStarted.value = true;
      }
      return true;
    } catch (e) {
      console.warn("[App] start failed:", e);
      return false;
    }
  }

  /** 展示機台換下一位來賓：停掉回答、斷線、清空畫面上的對話，下一句會開新的對話。 */
  function resetForNextVisitor(): void {
    lastQuestion = null;
    motionAudio.cancel();
    chat.interrupt();
    chat.disconnect();
    audio.stopAll();
    chat.messages.value = [];
    isTyping.value = false;
    isStarted.value = false;
  }

  async function handleSend(
    text: string,
    sourcePath?: string,
    referenceText?: string,
    speechLanguage?: string | null,
    displayText?: string,
  ): Promise<ComposerSendResult> {
    audioStall.reset();
    const question: QuestionArgs = [text, sourcePath, referenceText, speechLanguage, displayText];
    lastQuestion = question;
    turnTiming.begin(chat.mergesWithPending(sourcePath) ? "merged" : "superseded");
    if (
      !isStarted.value
      || !chat.sessionId.value
      || chat.state.value === "DISCONNECTED"
      || chat.state.value === "ERROR"
    ) {
      try {
        await audio.resumeContext();
        await chat.connect();

        const video = activeAvatarVideo();
        if (video?.paused) {
          const source = video.src;
          void playAvatarVideo(video).then(() => {
            if (video === activeAvatarVideo() && video.src === source && !video.paused) stage.autoplayUnlocked();
          }, (error: unknown) => {
            if (video !== activeAvatarVideo() || video.src !== source) return;
            if (isPlaybackBlocked(error)) stage.showAutoplayPrompt(error);
            else console.warn("[App] characterVideo play failed:", error);
          });
        }

        isStarted.value = true;
      } catch (e) {
        if (lastQuestion === question) lastQuestion = null;
        console.error("[App] Initial connection failed:", e);
        turnTiming.finish("error");
        return {
          accepted: false,
          message: "目前無法建立連線，內容已保留，請稍後再試。",
        };
      }
    }
    turnTiming.mark("sent");
    const result: SendMessageResult = chat.sendMessage(
      text,
      sourcePath,
      referenceText,
      speechLanguage,
      displayText,
    );
    if (!result.accepted && lastQuestion === question) lastQuestion = null;
    return result.accepted
      ? { accepted: true }
      : {
          accepted: false,
          message: result.reason === "empty"
            ? "請先輸入訊息。"
            : "連線尚未完成，內容已保留，請稍後再試。",
        };
  }

  function handleComposerSend(
    text: string,
    done: (result: ComposerSendResult) => void,
  ): void {
    void handleSend(text).then(done);
  }
  async function handleSettingsApply(): Promise<void> {
    await fetchPersonas(settings.projectId, { syncSelected: true });
    // Apply mode change before reconnecting so connect() uses the new mode
    chat.setProject(settings.projectId);
    chat.setPersona(settings.personaId);
    chat.setMode(settings.voiceMode);
    chat.disconnect();
    isStarted.value = false;
    await audio.resumeContext();
    try {
      await chat.connect();
      isStarted.value = true;
    } catch {
      isStarted.value = false;
      statusToastRef.value?.show("設定已儲存，但目前無法重新連線。");
    }
  }

  async function handleFatalRetry(): Promise<void> {
    if (fatalError.value?.code === "AVATAR_RENDERER") {
      fatalError.value = null;
      await bootstrapRenderer(undefined, true);
      return;
    }
    fatalError.value = null;
    try {
      await audio.resumeContext();
      chat.setProject(settings.projectId);
      chat.setPersona(settings.personaId);
      await chat.manualReconnect();
      isStarted.value = true;
    } catch {
      isStarted.value = false;
      fatalError.value = {
        code: "CONNECTION_FAILED",
        message: "重新連線失敗，請稍後再試。",
      };
    }
  }

  onUnmounted(() => {
    audioStall.dispose();
    clearTimeout(startPlaybackCheck);
    stopPromptTap();
    motionAudio.cancel();
    clearUnderrunTimer();
  });

  return { chat, audio, isStarted, isTyping, avatarSpeaking, avatarResponding, spokenReply, canSend, handleStart, playGreeting, resetForNextVisitor, handleSend, handleComposerSend, handleStopResponse, handleSettingsApply, handleFatalRetry };
}
