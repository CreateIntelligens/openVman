import { useEffect, useState } from "react";

import { ApiError } from "../api/common";
import { fetchKnowledgeDocument, saveKnowledgeDocument } from "../api/knowledge";
import { EMPTY_CONTENT_HASH } from "../api/personas";

const PATH = "TTS_PRONUNCIATION.md";
const TEMPLATE = "# 每行一條，格式為「詞 = 台羅」。\n# 井字號開頭為說明，空行會略過。\n哺乳室 = tshī-ling-sik\n";

interface SavedDocument {
  content: string;
  hash?: string;
  exists: boolean;
}

export default function TtsPronunciationEditor({ projectId }: { projectId: string }) {
  const [content, setContent] = useState("");
  const [saved, setSaved] = useState<SavedDocument | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let cancelled = false;
    setSaved(null);
    setContent("");
    setError("");
    setNotice("");
    fetchKnowledgeDocument(PATH)
      .then((document) => {
        if (cancelled) return;
        setContent(document.content);
        setSaved({ content: document.content, hash: document.content_hash, exists: true });
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        if (reason instanceof ApiError && reason.status === 404) {
          setContent(TEMPLATE);
          setSaved({ content: TEMPLATE, hash: EMPTY_CONTENT_HASH, exists: false });
        } else {
          setError(reason instanceof Error ? reason.message : "讀不到台語讀音表。");
        }
      });
    return () => { cancelled = true; };
  }, [projectId]);

  async function save() {
    if (!saved || saving) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const response = await saveKnowledgeDocument(PATH, content, saved.hash, false, projectId);
      setSaved({ content, hash: response.content_hash, exists: true });
      setNotice("已儲存，約一分鐘內生效。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "儲存失敗，請重試。");
    } finally {
      setSaving(false);
    }
  }

  const dirty = saved !== null && content !== saved.content;
  return (
    <section className="flex flex-col gap-3" aria-labelledby="tts-pronunciation-title">
      <h2 id="tts-pronunciation-title" className="text-sm font-semibold">台語讀音表</h2>
      <p id="tts-pronunciation-help" className="text-xs leading-5 text-content-muted">
        只影響台語語音（VoxCPM），畫面上的文字不變，儲存後約一分鐘生效。
        每行一條「詞 = 台羅」，最多採用前 500 條。
      </p>
      <textarea
        className="input min-h-[8rem] w-full resize-y font-mono text-xs"
        value={content}
        disabled={!saved || saving}
        aria-label="台語讀音表內容"
        aria-describedby="tts-pronunciation-help"
        placeholder={!saved && !error ? "讀取中…" : undefined}
        onChange={(event) => {
          setContent(event.target.value);
          setNotice("");
        }}
      />
      <div className="flex flex-wrap items-center gap-3">
        <button
          type="button" className="btn btn-primary" disabled={!saved || saving || (!dirty && saved.exists)}
          onClick={() => void save()}
        >
          {saving ? "儲存中…" : "儲存"}
        </button>
        <button
          type="button" className="btn btn-ghost" disabled={!dirty || saving}
          onClick={() => {
            if (saved) setContent(saved.content);
            setError("");
          }}
        >
          還原
        </button>
        {notice && <span role="status" className="text-xs text-content-muted">{notice}</span>}
      </div>
      {error && <p role="alert" className="text-sm text-danger">{error}</p>}
    </section>
  );
}
