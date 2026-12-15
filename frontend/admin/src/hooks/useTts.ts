import { useCallback, useEffect, useRef, useState } from "react";
import { fetchTtsProviders, openSpeechStream, synthesizeSpeech, type TtsProvider } from "../api";
import { isPcmStreamContentType, playPcmStream } from "../utils/ttsStream";
import { readScoped, writeScoped } from "../utils/scopedStorage";

type WebAudioWindow = Window & typeof globalThis & {
       webkitAudioContext?: typeof AudioContext;
};

function createAudioContext(): AudioContext | null {
       const AudioContextConstructor =
              window.AudioContext || (window as WebAudioWindow).webkitAudioContext;
       return AudioContextConstructor ? new AudioContextConstructor() : null;
}

import {
  parseTtsFallback,
  resolveAutoTtsSelection as resolveTtsSelection,
  resolveTtsVoiceSelection,
  SPEECH_STORAGE_KEYS,
  ttsCacheKey,
  TtsLruCache,
} from "@shared/speech";

const TTS_PROVIDER_STORAGE_KEY = SPEECH_STORAGE_KEYS.TTS_PROVIDER;
const TTS_VOICE_STORAGE_KEY = SPEECH_STORAGE_KEYS.TTS_VOICE;

type CachedSpeech = {
       audio: ArrayBuffer;
       fallback?: string;
};

export function useTts(enabled = true) {
       const [ttsProviders, setTtsProviders] = useState<TtsProvider[]>([]);
       const [ttsProvider, setTtsProvider] = useState(() => readScoped(TTS_PROVIDER_STORAGE_KEY) || "auto");
       const [ttsVoice, setTtsVoice] = useState(() => readScoped(TTS_VOICE_STORAGE_KEY) || "");
       const [ttsFallbackToast, setTtsFallbackToast] = useState("");
       const [ttsPrefetching, setTtsPrefetching] = useState(false);
       const [playingIndex, setPlayingIndex] = useState<number | null>(null);

       const audioRef = useRef<HTMLAudioElement | null>(null);
       const ttsAbortRef = useRef<AbortController | null>(null);
       const streamStopRef = useRef<(() => void) | null>(null);
       const ttsCacheRef = useRef<TtsLruCache<CachedSpeech>>(new TtsLruCache<CachedSpeech>());
       const ttsPrefetchAbortRef = useRef<AbortController | null>(null);
       // 回覆文字 → 那一輪使用者語音被判成的語言；之後按播放才念得跟預先合成的一樣。
       const speechLanguageByTextRef = useRef(new Map<string, string>());
       const toastTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
       const audioContextRef = useRef<AudioContext | null>(null);

       const ttsProviderRef = useRef(ttsProvider);
       ttsProviderRef.current = ttsProvider;
       const ttsVoiceRef = useRef(ttsVoice);
       ttsVoiceRef.current = ttsVoice;

       const activeTtsProvider = ttsProviders.find((provider) => provider.id === ttsProvider);

        useEffect(() => {
               if (!enabled) return;
               fetchTtsProviders()
                      .then((providers) => {
                             setTtsProviders(providers);
                             const storedProvider = readScoped(TTS_PROVIDER_STORAGE_KEY) || "auto";
                             const storedVoice = readScoped(TTS_VOICE_STORAGE_KEY) || "";

                             if (storedProvider === "auto") {
                                    setTtsProvider("auto");
                                    return;
                             }

                             const selection = resolveTtsVoiceSelection({
                                    availableProviders: providers,
                                    savedProvider: storedProvider,
                                    savedVoice: storedVoice,
                             });

                             // 退回的組合只用在這次，不寫回：這組鍵跟虛擬人前台共用（D11），
                             // 某個 TTS 節點一時探測不到就寫回，會把兩邊存的選擇都蓋掉。
                             if (selection.changed) {
                                    if (!selection.provider) {
                                           setTtsProvider("auto");
                                           setTtsVoice("");
                                    } else {
                                           setTtsProvider(selection.provider);
                                           setTtsVoice(selection.voice);
                                    }
                             } else {
                                    setTtsProvider(selection.provider);
                                    setTtsVoice(selection.voice);
                             }
                      })
                      .catch((reason) => console.warn("Failed to load TTS providers:", reason));
        }, [enabled]);

       const clearTtsPrefetchState = useCallback(() => {
              ttsPrefetchAbortRef.current?.abort();
              ttsCacheRef.current.clear();
       }, []);

       const stopAudio = useCallback(() => {
              ttsAbortRef.current?.abort();
              streamStopRef.current?.();
              streamStopRef.current = null;
              if (audioRef.current) {
                     audioRef.current.pause();
                     URL.revokeObjectURL(audioRef.current.src);
                     audioRef.current = null;
              }
              setPlayingIndex(null);
       }, []);

       const ensureAudioContext = useCallback((): AudioContext | null => {
              if (!audioContextRef.current) {
                     audioContextRef.current = createAudioContext();
              }
              return audioContextRef.current;
       }, []);

       // 回傳 false 表示這個回應不能串流（例如 mp3），交給整段路徑。
       const playStreamedSpeech = useCallback(async (response: Response, cacheKey: string, signal: AbortSignal, fallback?: string): Promise<boolean> => {
              const contentType = response.headers.get("Content-Type") ?? "";
              if (!response.ok || !response.body || !isPcmStreamContentType(contentType)) {
                     return false;
              }
              if (signal.aborted) return true;
              const ctx = ensureAudioContext();
              if (!ctx) return false;
              if (ctx.state === "suspended") {
                     await ctx.resume();
                     if (signal.aborted) return true;
              }
              if (fallback) {
                     setTtsFallbackToast(fallback);
                     if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
                     toastTimerRef.current = setTimeout(() => setTtsFallbackToast(""), 5000);
              }
              const playback = playPcmStream(response, ctx);
              streamStopRef.current = playback.stop;
              try {
                     const wav = await playback.done;
                     if (!signal.aborted) ttsCacheRef.current.set(cacheKey, { audio: wav, fallback });
              } finally {
                     if (streamStopRef.current === playback.stop) {
                            streamStopRef.current = null;
                            setPlayingIndex(null);
                     }
              }
              return true;
       }, [ensureAudioContext]);

       const playAudioBuffer = useCallback(async (buffer: ArrayBuffer, fallback?: string) => {
              if (fallback) {
                     setTtsFallbackToast(fallback);
                     if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
                     toastTimerRef.current = setTimeout(() => setTtsFallbackToast(""), 5000);
              }

              const blob = new Blob([buffer], { type: "audio/wav" });
              const url = URL.createObjectURL(blob);
              const audio = new Audio(url);
              audioRef.current = audio;

              const cleanup = () => {
                     if (audioRef.current !== audio) return;
                     setPlayingIndex(null);
                     audioRef.current = null;
                     URL.revokeObjectURL(url);
              };

              audio.onerror = cleanup;
              audio.onended = cleanup;
              audio.play().catch(cleanup);
       }, []);

       const prefetchTts = useCallback(async (text: string, speechLanguage = "") => {
              ttsPrefetchAbortRef.current?.abort();
              if (speechLanguage) speechLanguageByTextRef.current.set(text, speechLanguage);
              else speechLanguageByTextRef.current.delete(text);
              const selection = resolveTtsSelection(ttsProviderRef.current, ttsVoiceRef.current);
              const key = await ttsCacheKey(text, selection.provider, selection.voice, speechLanguage);
              if (ttsCacheRef.current.has(key)) {
                     return;
              }

              const controller = new AbortController();
              ttsPrefetchAbortRef.current = controller;
              setTtsPrefetching(true);
              try {
                     const { audio, fallback } = await synthesizeSpeech(text, {
                            ...selection,
                            speechLanguage,
                            signal: controller.signal,
                     });
                     ttsCacheRef.current.set(key, { audio, fallback });
              } catch (reason) {
                     if (!controller.signal.aborted) {
                            console.warn("TTS prefetch failed:", reason);
                     }
              } finally {
                     ttsPrefetchAbortRef.current = null;
                     setTtsPrefetching(false);
              }
       }, []);

       const playTts = useCallback(async (text: string, index: number) => {
              const shouldStopCurrent = playingIndex === index;
              stopAudio();
              if (shouldStopCurrent) {
                     return;
              }

              const controller = new AbortController();
              ttsAbortRef.current = controller;
              setPlayingIndex(index);

              const selection = resolveTtsSelection(ttsProviderRef.current, ttsVoiceRef.current);
              const speechLanguage = speechLanguageByTextRef.current.get(text) ?? "";
              const key = await ttsCacheKey(text, selection.provider, selection.voice, speechLanguage);
              if (controller.signal.aborted) return;
              const cached = ttsCacheRef.current.get(key);
              if (cached) {
                     await playAudioBuffer(cached.audio, cached.fallback);
                     return;
              }

              try {
                     // 先試串流端點：auto 或支援串流的 provider 會邊生成邊回 PCM；
                     // 回的不是 PCM（例如 mp3）就退回整段路徑。
                     if (!selection.provider || selection.provider === "voxcpm" || selection.provider === "gemini-tts" || selection.provider === "indextts" || selection.provider === "indextts-nurse") {
                            const response = await openSpeechStream(text, {
                                   ...selection, speechLanguage, signal: controller.signal,
                            });
                            const streamed = await playStreamedSpeech(
                                   response,
                                   key,
                                   controller.signal,
                                   parseTtsFallback(response.headers)?.message || response.headers.get("X-TTS-Fallback-Reason") || undefined,
                            );
                            if (streamed) return;
                     }
                     const { audio, fallback } = await synthesizeSpeech(text, {
                            ...selection,
                            speechLanguage,
                            signal: controller.signal,
                     });
                     if (controller.signal.aborted) return;
                     ttsCacheRef.current.set(key, { audio, fallback });
                     await playAudioBuffer(audio, fallback);
              } catch (reason) {
                     if (!controller.signal.aborted) {
                            console.error("TTS playback failed:", reason);
                            setPlayingIndex(null);
                     }
              }
       }, [playAudioBuffer, playStreamedSpeech, playingIndex, stopAudio]);

       const handleTtsProviderChange = useCallback((id: string) => {
              setTtsProvider(id);
              writeScoped(TTS_PROVIDER_STORAGE_KEY, id);
              const provider = ttsProviders.find((item) => item.id === id);
              const nextVoice = provider?.default_voice || "";
              setTtsVoice(nextVoice);
              writeScoped(TTS_VOICE_STORAGE_KEY, nextVoice);
       }, [ttsProviders]);

       const handleTtsVoiceChange = useCallback((voice: string) => {
              setTtsVoice(voice);
              writeScoped(TTS_VOICE_STORAGE_KEY, voice);
       }, []);

       useEffect(() => () => {
              ttsAbortRef.current?.abort();
              ttsPrefetchAbortRef.current?.abort();
              streamStopRef.current?.();
              audioRef.current?.pause();
              if (audioRef.current) URL.revokeObjectURL(audioRef.current.src);
              if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
              void audioContextRef.current?.close();
              audioContextRef.current = null;
       }, []);

       return {
              ttsProviders,
              ttsProvider,
              ttsVoice,
              ttsFallbackToast,
              ttsPrefetching,
              playingIndex,
              activeTtsProvider,
              setTtsFallbackToast,
              clearTtsPrefetchState,
              stopAudio,
              prefetchTts,
              playTts,
              handleTtsProviderChange,
              handleTtsVoiceChange,
       };
}
