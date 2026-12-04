import { apiFetch, fetchJson, getActiveProjectId, parseErrorMessage } from "./common";

export interface TtsVoiceItem {
  id: string;
  /** 選單顯示名稱；同一位錄音者在各引擎 ID 不同，名稱統一冠上錄音者。 */
  label?: string;
  in_project_scope?: boolean;
}

export interface TtsProvider {
  id: string;
  name: string;
  default_voice: string;
  voices: string[];
  voice_items?: TtsVoiceItem[];
  in_project_scope?: boolean;
}

/** 選單上顯示的聲音名稱；後端沒給名稱時顯示 ID。 */
export function voiceLabel(provider: TtsProvider | undefined, voiceId: string): string {
  return provider?.voice_items?.find((item) => item.id === voiceId)?.label || voiceId;
}

export interface SpeechResult {
  audio: ArrayBuffer;
  fallback?: string;
}

export async function fetchTtsProviders(projectId?: string): Promise<TtsProvider[]> {
  const url = projectId
    ? `/api/v1/tts/providers?project_id=${encodeURIComponent(projectId)}`
    : "/api/v1/tts/providers";
  return fetchJson<TtsProvider[]>(url);
}

export interface VoxcpmModel {
  id: string;
  label: string;
  kind: string;
  loaded: boolean;
}

/** VoxCPM catalog 裡可選的模型（完整 checkpoint 與 LoRA），只有管理員拿得到。 */
export async function fetchVoxcpmModels(): Promise<VoxcpmModel[]> {
  const payload = await fetchJson<{ models: VoxcpmModel[] }>("/api/v1/tts/voxcpm/models");
  return payload.models;
}

export interface SpeechPreview {
  audio: Blob;
  provider: string;
  fallback: boolean;
}

function addSpeechProject(body: Record<string, string>) {
  const language = body.speech_language?.toLowerCase().split("-")[0];
  if (!body.provider || body.provider === "auto" || body.provider === "voxcpm" || language === "nan") {
    body.project_id = getActiveProjectId();
  }
}

export async function synthesizeSpeechPreview(
  text: string,
  provider: string,
  voice: string,
  signal: AbortSignal,
  modelId = "",
): Promise<SpeechPreview> {
  const body: Record<string, string> = { input: text, provider, voice };
  addSpeechProject(body);
  if (modelId) body.model_id = modelId;
  const response = await apiFetch("/v1/audio/speech", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!response.ok) {
    throw new Error(`語音產生失敗：${await parseErrorMessage(response)}`);
  }
  // 各供應商可能回傳 WAV 或 MP3，保留伺服器實際的 MIME type。
  const audio = await response.blob();
  if (!audio.size || !audio.type.startsWith("audio/")) {
    throw new Error("未收到可播放的音訊，請換一個聲音或稍後重試。");
  }
  const actualProvider = response.headers.get("X-TTS-Provider") || "";
  return {
    audio,
    provider: actualProvider,
    fallback: response.headers.get("X-TTS-Fallback") === "true"
      || Boolean(provider && actualProvider && provider !== actualProvider),
  };
}

/** 打串流端點，回傳原始 Response 讓呼叫端邊收邊播；provider 空字串表示交給後端決定。 */
export async function openSpeechStream(
  text: string,
  opts?: { provider?: string; voice?: string; speechLanguage?: string; signal?: AbortSignal },
): Promise<Response> {
  const body: Record<string, string> = { text };
  if (opts?.provider) body.provider = opts.provider;
  if (opts?.voice) body.voice = opts.voice;
  if (opts?.speechLanguage) body.speech_language = opts.speechLanguage;
  addSpeechProject(body);
  return apiFetch("/api/v1/tts/stream", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: opts?.signal,
  });
}

export async function synthesizeSpeech(
  text: string,
  opts?: { provider?: string; voice?: string; speechLanguage?: string; signal?: AbortSignal },
): Promise<SpeechResult> {
  const provider = opts?.provider;
  if (provider === "voxcpm") {
    try {
      const res = await openSpeechStream(text, opts);
      if (res.ok) {
        const audio = await res.arrayBuffer();
        const fallbackReason = res.headers.get("X-TTS-Fallback-Reason") || undefined;
        return { audio, fallback: fallbackReason };
      }
    } catch {
      // 串流端點異常時往下 fallback 至 /v1/audio/speech
    }
  }

  const body: Record<string, string> = { input: text };
  if (opts?.provider) body.provider = opts.provider;
  if (opts?.voice) body.voice = opts.voice;
  if (opts?.speechLanguage) body.speech_language = opts.speechLanguage;
  addSpeechProject(body);

  const res = await apiFetch("/v1/audio/speech", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: opts?.signal,
  });
  if (!res.ok) {
    throw new Error(await parseErrorMessage(res));
  }
  const audio = await res.arrayBuffer();
  const fallbackReason = res.headers.get("X-TTS-Fallback-Reason") || undefined;
  return { audio, fallback: fallbackReason };
}
