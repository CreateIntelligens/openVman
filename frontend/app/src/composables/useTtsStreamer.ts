/**
 * useTtsStreamer — synthesizes speech from the backend TTS service.
 *
 * Two paths based on provider:
 *   - provider === 'indextts': POST /api/v1/tts/stream (IndexTTS streaming, low latency)
 *   - provider === 'indextts-nurse': same endpoint with provider + voice (the second IndexTTS server)
 *   - provider === 'auto' + IndexTTS is available: POST /api/v1/tts/stream (character = IndexTTS default)
 *   - provider === 'auto' + only VoxCPM is available: POST /api/v1/tts/stream (no character; backend picks VoxCPM)
 *     Response: audio/wav — 44-byte header + raw PCM 16 kHz mono Int16 LE, chunked
 *   - all others (edge, gcp, aws…): POST /v1/audio/speech (full file, multi-provider)
 *     Response: provider-native audio. Encoded formats are decoded to 16 kHz mono PCM.
 */

import { apiFetch } from '../api/http'
import {
  audioResponseNeedsDecode,
  decodedAudioBufferToPcmChunks,
  isPcmStreamContentType,
  isWavContentType,
  pcmChunksFromAudioBytes,
  rawPcmSampleRate,
  streamPcmResponse,
} from "@shared/speech";

export {
  audioResponseNeedsDecode,
  decodedAudioBufferToPcmChunks,
  pcmChunksFromAudioBytes,
};
const STREAM_ENDPOINT = "/api/v1/tts/stream";
const SPEECH_ENDPOINT = "/v1/audio/speech";
const DEFAULT_CHARACTER = "hayley";
const PCM_SAMPLE_RATE = 16000;

/**
 * 等後端回 header 的上限：後端 TTS 鏈期限再多 5 秒。照後端預設計算
 * （TTS_NODE_* 每站 10 秒＋每字 0.1 秒、封頂 120；鏈 ×1.5、封頂 150；Edge 尾段 8 秒＋每字
 * 0.03 秒），後端正常會在期限內回音檔或錯誤，這裡只防後端整個卡住讓畫面一直轉。
 * header 到了就不再計時：串流的停頓由後端收尾，整段合成的 header 本來就在合成完才來。
 * 後端預設改了要一起改（tests/test_upstream_timeouts.py 會檢查）。
 */
export function ttsResponseTimeoutMs(chars: number): number {
  const node = Math.min(120, 10 + 0.1 * chars);
  const hops = Math.min(150, 1.5 * node);
  const edge = Math.min(120, 8 + 0.03 * chars);
  return Math.round((hops + edge + 5) * 1000);
}

export class TtsTimeoutError extends Error {
  constructor(seconds: number) {
    super(`語音合成逾時（${seconds} 秒沒有回應）`);
    this.name = "TtsTimeoutError";
  }
}

type SpeakOptions = {
  character?: string;
  provider?: string;
  voice?: string;
  /** 固定的話（開場白）：合成一次就留在記憶體，下次直接重播。 */
  reuse?: boolean;
  /** 併入串流請求的欄位，例如 project_id、language_routes（台語分流時後端改用 VoxCPM）。 */
  extraBody?: Record<string, string>;
  _retried403?: boolean;
};
type TtsBodyBuilder = (text: string, opts: SpeakOptions) => Record<string, string>;

export interface TtsVoiceItem {
  id: string;
  /** 選單顯示名稱；同一位錄音者在各引擎 ID 不同，名稱統一冠上錄音者。 */
  label?: string;
  in_project_scope?: boolean;
}

export interface TtsProvider {
  id: string;
  name: string;
  available?: boolean;
  default_voice: string;
  voices: string[];
  in_project_scope?: boolean;
  voice_items?: TtsVoiceItem[];
}

export interface TtsFallbackEvent {
  provider: string;
  reason: string;
  message: string;
  voice?: string;
}

export interface TtsStreamerOptions {
  /** Called with each PCM chunk (16 kHz mono, Int16 LE) as it arrives. */
  onPcmChunk: (pcm: Int16Array) => void | Promise<void>;
  /** Called once, right before the first PCM chunk is emitted. */
  onFirstAudio?: () => void;
  /** Called once when the stream finishes successfully. */
  onEnd?: () => void;
  /** Called when the request fails or is aborted with an error. */
  onError?: (err: unknown) => void;
  /** Called when backend TTS falls back to another provider or project scope voice (D10). */
  onFallback?: (fallback: TtsFallbackEvent) => void;
  /** Default character for IndexTTS when speak() is called without one. */
  defaultCharacter?: string;
  /** Override the streaming TTS endpoint. */
  streamEndpoint?: string;
  /** Override the full-file speech endpoint. */
  speechEndpoint?: string;
  /** Extra headers for TTS requests. */
  requestHeaders?: () => Record<string, string>;
  /** Decide whether a provider should use the streaming endpoint. */
  shouldUseStream?: (provider: string) => boolean;
  /** Available backend TTS providers, used to route auto mode to IndexTTS streaming. */
  ttsProviders?: () => TtsProvider[];
  /** Optional project default voice or getter to retrieve it for 403 fallback. */
  getProjectDefaultVoice?: () => { provider?: string; voice?: string } | string | null | undefined;
  /** Build the request body for the streaming endpoint. */
  buildStreamBody?: TtsBodyBuilder;
  /** Build the request body for the speech endpoint. */
  buildSpeechBody?: TtsBodyBuilder;
}

export function useTtsStreamer(options: TtsStreamerOptions) {
  const defaultCharacter = options.defaultCharacter ?? DEFAULT_CHARACTER;
  const streamEndpoint = options.streamEndpoint ?? STREAM_ENDPOINT;
  const speechEndpoint = options.speechEndpoint ?? SPEECH_ENDPOINT;

  const savedSpeech = createSavedSpeech();
  let controller: AbortController | null = null;
  let activeReader: ReadableStreamDefaultReader<Uint8Array> | null = null;

  function requestHeaders(): Record<string, string> {
    return { "Content-Type": "application/json", ...(options.requestHeaders?.() ?? {}) };
  }

  function getTtsProviders(): TtsProvider[] {
    return options.ttsProviders?.() ?? [];
  }

  function getIndexTtsProvider(): TtsProvider | undefined {
    return getTtsProviders().find((candidate) => normalizedProvider(candidate.id) === "indextts");
  }

  function hasVoxCpmProvider(): boolean {
    return getTtsProviders().some((candidate) => normalizedProvider(candidate.id) === "voxcpm");
  }

  function shouldUseStream(provider: string): boolean {
    if (options.shouldUseStream) return options.shouldUseStream(provider);

    const normalized = normalizedProvider(provider);
    if (
      !normalized
      || normalized === "indextts"
      || normalized === "indextts-nurse"
      || normalized === "gemini-tts"
      || normalized === "voxcpm"
    ) return true;
    // auto 由後端挑鏈上第一個能串流的 provider：有 IndexTTS 走 IndexTTS，否則 VoxCPM。
    if (normalized === "auto") return Boolean(getIndexTtsProvider()) || hasVoxCpmProvider();
    return false;
  }

  function resolveStreamCharacter(opts: SpeakOptions): string {
    if (opts.character) return opts.character;

    const provider = normalizedProvider(opts.provider ?? "");
    const indexProvider = getIndexTtsProvider();
    if (provider === "auto") {
      return indexProvider?.default_voice || defaultCharacter;
    }
    return opts.voice || indexProvider?.default_voice || defaultCharacter;
  }

  function buildStreamBody(text: string, opts: SpeakOptions): Record<string, string> {
    if (options.buildStreamBody) return options.buildStreamBody(text, opts);

    const provider = normalizedProvider(opts.provider ?? "");
    // nurse 那台的聲音 ID 帶前綴，一定要連 provider 一起送，不能當 IndexTTS 角色名。
    if (provider === "gemini-tts" || provider === "voxcpm" || provider === "indextts-nurse") {
      const body: Record<string, string> = { text, provider };
      if (opts.voice) body.voice = opts.voice;
      return body;
    }
    if (provider === "auto" && !getIndexTtsProvider()) {
      // 沒有 IndexTTS 時後端會用 VoxCPM；不能塞 IndexTTS 的角色名當 voice，否則對不到 preset。
      const body: Record<string, string> = { text };
      if (opts.voice) body.voice = opts.voice;
      return body;
    }

    return { text, character: resolveStreamCharacter(opts) };
  }

  function buildSpeechBody(text: string, opts: SpeakOptions, provider: string): Record<string, string> {
    if (options.buildSpeechBody) return options.buildSpeechBody(text, opts);

    const body: Record<string, string> = { input: text };
    if (provider !== 'auto') body.provider = provider;
    if (opts.voice) body.voice = opts.voice;
    return body;
  }

  async function speak(
    text: string,
    opts: SpeakOptions = {},
  ): Promise<void> {
    cancel();

    const trimmed = text?.trim();
    if (!trimmed) return;

    const abort = new AbortController();
    controller = abort;

    const provider = opts.provider ?? '';
    const useStream = shouldUseStream(provider);
    // 整檔合成也要帶專案與這一輪的語言：前台講台語時會換成只走整檔的 CosyVoice，
    // 少了 speech_language，後端不會查台語詞表，也不會在 CosyVoice 失敗時改由 VoxCPM 備援。
    const requestBody = JSON.stringify({
      ...(useStream ? buildStreamBody(trimmed, opts) : buildSpeechBody(trimmed, opts, provider)),
      ...(opts.extraBody ?? {}),
    });
    const speechKey = opts.reuse ? `${useStream}|${requestBody}` : "";
    const saved = speechKey ? savedSpeech.get(speechKey) : undefined;
    if (saved) {
      const emitSaved = createPcmEmitter(options);
      for (const pcm of saved) {
        if (abort.signal.aborted) return;
        await emitSaved(pcm);
      }
      if (controller === abort) controller = null;
      if (!abort.signal.aborted) options.onEnd?.();
      return;
    }

    const currentVoice = opts.voice ?? opts.character ?? '';
    const timeoutMs = ttsResponseTimeoutMs(trimmed.length);
    let timedOut = false;
    let timer: ReturnType<typeof setTimeout> | null = setTimeout(() => {
      timedOut = true;
      abort.abort();
    }, timeoutMs);
    const stopTimer = () => {
      if (timer !== null) clearTimeout(timer);
      timer = null;
    };

    try {
      const response = await apiFetch(
        useStream ? streamEndpoint : speechEndpoint,
        {
          method: "POST",
          headers: requestHeaders(),
          body: requestBody,
          signal: abort.signal,
        },
      );
      stopTimer();

      if (response.status === 403) {
        let fallbackVoice = "";
        let fallbackProvider = "";
        const def = options.getProjectDefaultVoice?.();
        if (typeof def === "string" && def) {
          fallbackVoice = def;
        } else if (def && typeof def === "object") {
          fallbackVoice = def.voice ?? "";
          fallbackProvider = def.provider ?? "";
        }

        const providers = options.ttsProviders?.() ?? [];
        if (!fallbackVoice) {
          const inScopeProvider = providers.find((p) => p.in_project_scope !== false);
          if (inScopeProvider) {
            const inScopeVoice =
              inScopeProvider.voice_items?.find((vi) => vi.in_project_scope !== false)?.id ??
              inScopeProvider.default_voice ??
              inScopeProvider.voices[0];
            if (inScopeVoice) {
              fallbackVoice = inScopeVoice;
              fallbackProvider = inScopeProvider.id;
            }
          }
        } else if (!fallbackProvider) {
          const found = providers.find(
            (p) =>
              p.voices.includes(fallbackVoice) ||
              p.voice_items?.some((vi) => vi.id === fallbackVoice),
          );
          if (found) fallbackProvider = found.id;
        }

        if (fallbackVoice && currentVoice !== fallbackVoice && !opts._retried403) {
          const message = `這個聲音在本專案不可用，已改用 ${fallbackVoice}`;
          options.onFallback?.({
            provider: fallbackProvider || provider,
            reason: "project_scope_forbidden",
            message,
            voice: fallbackVoice,
          });
          return await speak(text, {
            ...opts,
            voice: fallbackVoice,
            character: fallbackVoice,
            provider: fallbackProvider || provider,
            _retried403: true,
          });
        }
      }

      if (!response.ok) {
        throw new Error(`TTS request failed: ${response.status} ${response.statusText}`);
      }

      const fallbackReason = response.headers.get("X-TTS-Fallback-Reason");
      const fallbackFlag = response.headers.get("X-TTS-Fallback") === "true";
      const actualProvider = response.headers.get("X-TTS-Provider") || "";
      if (fallbackReason || fallbackFlag) {
        const reason = fallbackReason || "伺服器服務暫時無法連線";
        const message = actualProvider
          ? `語音引擎已自動切換為 ${actualProvider}（原因：${reason}）`
          : `語音引擎已自動切換（原因：${reason}）`;
        options.onFallback?.({
          provider: actualProvider,
          reason,
          message,
          voice: currentVoice,
        });
      }

      // 備援引擎的聲音不留：主要引擎恢復後要換回原本的聲音。
      const recording: Int16Array[] | null = speechKey && !fallbackReason && !fallbackFlag ? [] : null;
      const emitToPlayer = createPcmEmitter(options);
      const emitPcmChunk = async (pcm: Int16Array): Promise<void> => {
        recording?.push(pcm.slice());
        await emitToPlayer(pcm);
      };

      const contentType = response.headers.get("Content-Type") ?? "";
      if (useStream && streamResponseCanEmitPcm(contentType)) {
        await streamPcmResponse(
          response,
          abort.signal,
          {
            onPcmChunk: emitPcmChunk,
            setActiveReader: (reader) => {
              activeReader = reader;
            },
            stripWavHeader: streamResponseHasWavHeader(contentType),
            sourceSampleRate: rawPcmSampleRate(contentType) ?? undefined,
            targetSampleRate: PCM_SAMPLE_RATE,
          },
        );
      } else {
        await emitSpeechResponseChunks(response, abort.signal, emitPcmChunk);
      }

      if (!abort.signal.aborted) {
        // 收完整段才留；中途被打斷或出錯的只有前半句。
        if (recording?.length) savedSpeech.set(speechKey, recording);
        options.onEnd?.();
      }
    } catch (err) {
      const isAbort =
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError");
      if (timedOut) {
        // 是我們自己的逾時，不是使用者打斷：照一般錯誤處理，畫面才不會停在等待。
        options.onError?.(new TtsTimeoutError(Math.round(timeoutMs / 1000)));
      } else if (!isAbort) {
        options.onError?.(err);
      }
    } finally {
      stopTimer();
      if (controller === abort) controller = null;
      activeReader = null;
    }
  }

  function cancel(): void {
    if (activeReader) {
      try { void activeReader.cancel(); } catch { /* ignore */ }
    }
    if (controller) {
      try { controller.abort(); } catch { /* ignore */ }
      controller = null;
    }
  }

  return { speak, cancel };
}

/**
 * 同一句固定的話（開場白）合成一次就重播：展示機每換一位來賓都會再念，不必每次等合成、每次計費。
 * 只放記憶體，重新載入就清掉；過一小時重新合成，後台改了讀音或聲音才跟得上。
 */
const SAVED_SPEECH_MS = 60 * 60 * 1000;
const SAVED_SPEECH_MAX = 8;

function createSavedSpeech() {
  const entries = new Map<string, { pcm: Int16Array[]; at: number }>();
  return {
    get(key: string): Int16Array[] | undefined {
      const entry = entries.get(key);
      if (!entry) return undefined;
      if (Date.now() - entry.at < SAVED_SPEECH_MS) return entry.pcm;
      entries.delete(key);
      return undefined;
    },
    set(key: string, pcm: Int16Array[]): void {
      entries.delete(key);
      entries.set(key, { pcm, at: Date.now() });
      const oldest = entries.keys().next().value;
      if (entries.size > SAVED_SPEECH_MAX && oldest !== undefined) entries.delete(oldest);
    },
  };
}

function createPcmEmitter(options: TtsStreamerOptions): (pcm: Int16Array) => Promise<void> {
  let firstAudioNotified = false;

  return async (pcm: Int16Array): Promise<void> => {
    if (pcm.length === 0) return;
    if (!firstAudioNotified) {
      firstAudioNotified = true;
      options.onFirstAudio?.();
    }
    await options.onPcmChunk(pcm);
  };
}

async function emitSpeechResponseChunks(
  response: Response,
  signal: AbortSignal,
  emitPcmChunk: (pcm: Int16Array) => Promise<void>,
): Promise<void> {
  const contentType = response.headers.get("Content-Type") ?? "";
  assertAudioContentType(contentType);
  const audioBytes = await response.arrayBuffer();
  if (signal.aborted) return;

  const pcmChunks = audioResponseNeedsDecode(contentType)
    ? await decodeEncodedAudioBytes(audioBytes)
    : pcmChunksFromAudioBytes(new Uint8Array(audioBytes), contentType);

  for (const pcm of pcmChunks) {
    if (signal.aborted) break;
    await emitPcmChunk(pcm);
  }
}

async function decodeEncodedAudioBytes(audioBytes: ArrayBuffer): Promise<Int16Array[]> {
  const ctx = createDecodeAudioContext();
  try {
    const decoded = await ctx.decodeAudioData(audioBytes.slice(0));
    return decodedAudioBufferToPcmChunks(decoded);
  } finally {
    try {
      await ctx.close();
    } catch {
      void 0;
    }
  }
}

function createDecodeAudioContext(): AudioContext {
  const AudioContextCtor = window.AudioContext
    || (window as Window & { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AudioContextCtor) {
    throw new Error("目前瀏覽器不支援 AudioContext");
  }
  return new AudioContextCtor();
}

function normalizedProvider(provider: string): string {
  return provider.trim().toLowerCase();
}

function normalizeContentType(contentType: string): string {
  return contentType.split(";")[0]?.trim().toLowerCase() ?? "";
}

function assertAudioContentType(contentType: string): void {
  const type = normalizeContentType(contentType);
  if (type && !type.startsWith("audio/")) {
    throw new Error(`TTS response is not audio: ${type}`);
  }
}

function streamResponseCanEmitPcm(contentType: string): boolean {
  const type = normalizeContentType(contentType);
  return !type || isWavContentType(type) || isPcmStreamContentType(type);
}

function streamResponseHasWavHeader(contentType: string): boolean {
  const type = normalizeContentType(contentType);
  return !type || isWavContentType(type);
}
