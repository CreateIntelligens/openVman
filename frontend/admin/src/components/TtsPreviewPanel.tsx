import { useEffect, useRef, useState, type FormEvent } from "react";

import { getActiveProjectId } from "../api/common";
import {
  fetchTtsProviders,
  fetchVoxcpmModels,
  synthesizeSpeechPreview,
  voiceLabel,
  type TtsProvider,
  type VoxcpmModel,
} from "../api/tts";
import Select from "./Select";
import TtsPronunciationEditor from "./TtsPronunciationEditor";
import TtsSpokenEditor from "./TtsSpokenEditor";

const SAMPLE_TEXT = "你好，歡迎使用 openVman。這是一段語音試聽，請確認聲音與語速是否合適。";
const VOXCPM = "voxcpm";
const DEFAULT_MODEL_LABEL = "預設（沿用目前載入的模型）";

function modelLabel(model: VoxcpmModel): string {
  return model.loaded ? `${model.label}（目前載入）` : model.label;
}

function defaultVoice(provider?: TtsProvider): string {
  if (provider?.voices.includes(provider.default_voice)) return provider.default_voice;
  return provider?.voices[0] || "";
}

export default function TtsPreviewPanel() {
  const projectId = getActiveProjectId();
  const [providers, setProviders] = useState<TtsProvider[]>([]);
  const [provider, setProvider] = useState("");
  const [voice, setVoice] = useState("");
  const [models, setModels] = useState<VoxcpmModel[] | null>(null);
  const [modelId, setModelId] = useState("");
  const [text, setText] = useState(SAMPLE_TEXT);
  const [loading, setLoading] = useState(true);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [audioUrl, setAudioUrl] = useState("");
  const audioRef = useRef<HTMLAudioElement>(null);
  const requestRef = useRef<AbortController | null>(null);
  const urlRef = useRef("");
  const activeProvider = providers.find((item) => item.id === provider);
  const isVoxcpm = provider === VOXCPM;
  const activeModel = models?.find((item) => item.id === modelId);
  // 一般帳號拿不到清單（後端只給管理員），只剩預設選項時不顯示選單。
  const showModels = isVoxcpm && Boolean(models?.length);
  const canSubmit = !loading && !loadError && Boolean(activeProvider && text.trim());

  useEffect(() => {
    let disposed = false;
    setLoading(true);
    setLoadError("");
    fetchTtsProviders().then((items) => {
      if (disposed) return;
      // 明確選定供應商，才能比較各個聲音；不把自動 fallback 當成一個聲音。
      const selectable = items.filter((item) => item.id !== "auto" && item.voices.length > 0);
      setProviders(selectable);
      setProvider(selectable[0]?.id || "");
      setVoice(defaultVoice(selectable[0]));
    }).catch(() => {
      if (!disposed) setLoadError("無法載入可用聲音，請重試。");
    }).finally(() => {
      if (!disposed) setLoading(false);
    });
    return () => { disposed = true; };
  }, [loadAttempt]);

  useEffect(() => {
    if (!isVoxcpm || models !== null) return;
    let disposed = false;
    // 清單拿不到就只留預設選項，試聽照常可用。
    fetchVoxcpmModels().then((items) => {
      if (!disposed) setModels(items);
    }).catch(() => {
      if (!disposed) setModels([]);
    });
    return () => { disposed = true; };
  }, [isVoxcpm, models]);

  useEffect(() => {
    return () => {
      requestRef.current?.abort();
      if (urlRef.current) URL.revokeObjectURL(urlRef.current);
    };
  }, []);

  useEffect(() => {
    const audio = audioRef.current;
    if (!audioUrl || !audio) return;
    let disposed = false;
    void audio.play().catch(() => {
      if (!disposed) setStatus((previous) => `${previous} 請按下方播放鍵開始試聽。`);
    });
    return () => {
      disposed = true;
      audio.pause();
    };
  }, [audioUrl]);

  function clearAudio(): void {
    audioRef.current?.pause();
    if (urlRef.current) URL.revokeObjectURL(urlRef.current);
    urlRef.current = "";
    setAudioUrl("");
  }

  function resetPlaybackState(): void {
    clearAudio();
    setStatus("");
    setError("");
  }

  function stop(): void {
    requestRef.current?.abort();
    requestRef.current = null;
    setBusy(false);
    clearAudio();
    setStatus("已停止試聽。");
  }

  async function submit(event: FormEvent): Promise<void> {
    event.preventDefault();
    if (!canSubmit || requestRef.current) return;
    resetPlaybackState();
    setBusy(true);
    const controller = new AbortController();
    requestRef.current = controller;
    try {
      const result = await synthesizeSpeechPreview(
        text.trim(), provider, voice, controller.signal, isVoxcpm ? modelId : "",
      );
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(result.audio);
      urlRef.current = url;
      setAudioUrl(url);
      const actualName = providers.find((item) => item.id === result.provider)?.name
        || result.provider || activeProvider?.name || "";
      setStatus(result.fallback
        ? `原選聲音未能提供，本次由 ${actualName} 備援產生。`
        : `語音已就緒 · ${actualName}`);
    } catch (reason) {
      if (!controller.signal.aborted) {
        setError(reason instanceof Error ? reason.message : "語音產生失敗，請重試。");
      }
    } finally {
      if (requestRef.current === controller) {
        requestRef.current = null;
        setBusy(false);
      }
    }
  }

  return (
    <>
      <p className="page-subtitle">選擇聲音，輸入一段文字，直接聽聽效果。</p>
      <form onSubmit={(event) => void submit(event)} className="flex flex-col gap-6 pt-4">
        {loading && <p role="status" className="text-sm text-content-muted">載入可用聲音中…</p>}
        {loadError && <p role="alert" className="text-sm text-danger">{loadError}</p>}
        {!loading && !providers.length && !loadError && (
          <p role="status" className="text-sm text-content-muted">目前沒有可試聽的聲音，請聯絡管理員配置聲音授權。</p>
        )}
        {!loading && (loadError || !providers.length) && (
          <button
            type="button"
            className="btn btn-ghost self-start"
            onClick={() => setLoadAttempt((value) => value + 1)}
          >
            重新載入聲音
          </button>
        )}
        <div className={`grid grid-cols-1 gap-4 ${showModels ? "md:grid-cols-3" : "md:grid-cols-2"}`}>
          <div className="min-w-0 space-y-2">
            <span className="text-sm font-medium">供應商</span>
            <Select
              ariaLabel="供應商"
              value={provider}
              disabled={loading || busy || !providers.length}
              placeholder="選擇供應商"
              options={providers.map((item) => ({
                value: item.id,
                label: item.name,
                in_project_scope: item.in_project_scope,
              }))}
              onChange={(id) => {
                resetPlaybackState();
                setProvider(id);
                setVoice(defaultVoice(providers.find((item) => item.id === id)));
                setModelId("");
              }}
            />
          </div>
          <div className="min-w-0 space-y-2">
            <span className="text-sm font-medium">聲音</span>
            <Select
              ariaLabel="聲音"
              value={voice}
              disabled={loading || busy || !activeProvider}
              placeholder="選擇聲音"
              options={(activeProvider?.voices || []).map((value) => {
                const voiceItem = activeProvider?.voice_items?.find((item) => item.id === value);
                const inScope = voiceItem ? voiceItem.in_project_scope : activeProvider?.in_project_scope;
                return {
                  value,
                  label: voiceLabel(activeProvider, value),
                  in_project_scope: inScope,
                };
              })}
              onChange={(value) => {
                resetPlaybackState();
                setVoice(value);
              }}
            />
          </div>
          {showModels && (
            <div className="min-w-0 space-y-2">
              <span className="text-sm font-medium">模型</span>
              <Select
                ariaLabel="模型"
                value={modelId}
                disabled={loading || busy}
                options={[
                  { value: "", label: DEFAULT_MODEL_LABEL },
                  ...(models ?? []).map((item) => ({ value: item.id, label: modelLabel(item) })),
                ]}
                onChange={(value) => {
                  resetPlaybackState();
                  setModelId(value);
                }}
              />
            </div>
          )}
        </div>
        {/* LoRA 疊在目前載入的底模上直接套用；只有換成別的完整 checkpoint 才要重載。 */}
        {showModels && activeModel?.kind === "full" && !activeModel.loaded && (
          <p className="text-sm text-content-muted">
            換成這個底模時 VoxCPM 會重新載入，約需 30～40 秒，期間其他人的 VoxCPM 語音也會等待。
          </p>
        )}
        <div className="space-y-2">
          <label htmlFor="tts-preview-text" className="text-sm font-medium">試聽文字</label>
          <textarea
            id="tts-preview-text"
            className="input w-full resize-y"
            rows={5}
            maxLength={1000}
            value={text}
            disabled={busy}
            required
            aria-describedby="tts-preview-limit"
            onChange={(event) => {
              resetPlaybackState();
              setText(event.target.value);
            }}
          />
          <p id="tts-preview-limit" className="text-sm text-content-muted">{text.length} / 1000 字</p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button type="submit" className="btn btn-primary whitespace-nowrap" disabled={!canSubmit || busy}>
            {busy ? "語音產生中…" : "試聽"}
          </button>
          {(busy || audioUrl) && (
            <button type="button" className="btn btn-ghost whitespace-nowrap" onClick={stop}>
              停止試聽
            </button>
          )}
        </div>
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        {status && <p role="status" className="text-sm text-content-muted">{status}</p>}
        {audioUrl && (
          <audio
            ref={audioRef}
            src={audioUrl}
            controls
            aria-label="試聽播放器"
            className="w-full"
            onError={() => setError("音訊無法播放，請換一個聲音或重新試聽。")}
          />
        )}
      </form>
      <div className="flex flex-col gap-6 pt-6">
        <TtsSpokenEditor key={`spoken-${projectId}`} projectId={projectId} />
        <TtsPronunciationEditor key={projectId} projectId={projectId} />
      </div>
    </>
  );
}
