import { useEffect, useRef, useState, type FormEvent } from "react";

import type { KnowledgeLanguage, QaQuestionRow } from "../../../api/knowledge";
import { useUnsavedChanges } from "../../../context/NavigationGuardContext";
import type { MergedQaItem, QaImageKind } from "../../../hooks/useQaNodes";
import { KNOWLEDGE_LANGUAGE_LABELS } from "../helpers";
import QaImagePreview from "../QaImagePreview";
import { findMergedRow, type QuestionApi, type QuestionDraft } from "./questionMutations";

export type ImageKind = QaImageKind | "";
export type CategoryClosure = "上層已關閉" | "分類已關閉";
export const IMAGE_KIND_LABELS: Record<ImageKind, string> = { "": "未判定", qr: "QR", image: "圖片" };

/**
 * 點這些區塊不算「點面板外面」：題目清單、「新增一題」、題目搜尋結果本來就會切換到另一題
 * （有未儲存內容時由 navigation guard 先問），另外收起會讓那一下點擊變成先關再開。
 */
const KEEPS_QUESTION_EDITOR = "data-keeps-question-editor";

export interface CategoryOption {
  id: string;
  label: string;
  /** 放在語言分類（中文／English…）底下才有；沒有的分類不分語言，任何語言都能選。 */
  language?: KnowledgeLanguage;
}

interface Props {
  row: QaQuestionRow | null;
  category: string;
  categories: CategoryOption[];
  /** 新增題目時預先帶入的語言（例如頁首已選語言）；沒有就讓使用者自己選。 */
  defaultLanguage?: KnowledgeLanguage;
  api: QuestionApi;
  categoryClosure: (id: string) => CategoryClosure | undefined;
  locked: boolean;
  onClose: () => void;
  onSave: (draft: QuestionDraft, baseline?: MergedQaItem) => Promise<void>;
  onTest: () => void;
  onDelete: () => void;
  onDetach?: () => void;
  onMount?: () => void;
  onOpenDocument: () => void;
}

export default function QuestionEditor({
  row, category, categories, defaultLanguage, api, categoryClosure, locked,
  onClose, onSave, onTest, onDelete, onDetach, onMount, onOpenDocument,
}: Props) {
  const [draft, setDraft] = useState<QuestionDraft>(() => ({
    q: row?.question ?? "",
    a: row?.answer ?? "",
    img: row?.image ?? "",
    url: row?.url ?? "",
    hidden: row?.hidden_in_file ?? false,
    category,
  }));
  const [imageKind, setImageKind] = useState<ImageKind>(row?.image_kind ?? "");
  const [original, setOriginal] = useState(draft);
  const [baseline, setBaseline] = useState<MergedQaItem>();
  const [loading, setLoading] = useState(Boolean(row && category));
  const [loadFailed, setLoadFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);
  const panel = useRef<HTMLElement>(null);
  const imageInput = useRef<HTMLInputElement>(null);
  const isOffMenu = Boolean(row && !category);
  // VH-449：新增題目要先選語言。題目的語言由它放的語言分類決定，所以選了語言，分類只列該語言的；
  // 編輯既有題目不顯示這個欄位，沿用原本的分類範圍。
  const needsLanguage = !row;
  const [language, setLanguage] = useState<KnowledgeLanguage | "">(
    () => categories.find((option) => option.id === category)?.language ?? defaultLanguage ?? "",
  );
  const missingLanguage = needsLanguage && !language;
  const categoryChoices = needsLanguage
    ? categories.filter((option) => !option.language || option.language === language)
    : categories;
  const dirty = JSON.stringify(draft) !== JSON.stringify(original);
  useUnsavedChanges("knowledge-question-editor", dirty, "題目", saving || uploading);

  useEffect(() => {
    heading.current?.scrollIntoView?.({ block: "nearest" });
    heading.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    if (!row || !category) return;
    let ignore = false;
    void api.fetchMergedQa(category).then((rows) => {
      if (ignore) return;
      const item = findMergedRow(rows, row);
      if (!item) throw new Error("找不到這一題");
      setBaseline(item);
      const initial: QuestionDraft = {
        q: item.q, a: item.a, img: item.img ?? "", url: item.url ?? "",
        hidden: Boolean(item.hidden), category,
      };
      setImageKind(item.image_kind ?? "");
      setOriginal(initial);
      setDraft(initial);
    }).catch(() => {
      if (!ignore) setLoadFailed(true);
    }).finally(() => {
      if (!ignore) setLoading(false);
    });
    return () => { ignore = true; };
    // 傳進來的是開啟時的題目快照；其他操作重抓清單時，保留這份草稿。
  }, [api.fetchMergedQa, category, row]);

  // VH-448：點面板以外的地方收起面板。onClose 由頁面包在 navigation guard 裡，
  // 有未儲存的內容會先跳「尚有未儲存的變更」確認，沒有就直接收起。
  const busy = saving || uploading;
  useEffect(() => {
    if (busy) return;
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Element) || !target.isConnected) return;
      if (panel.current?.contains(target)) return;
      // 對話框（確認視窗、放到其他分類等）是從面板開出來的，在裡面操作不算點外面。
      if (target.closest(`dialog, [role="dialog"], [aria-modal="true"], [${KEEPS_QUESTION_EDITOR}]`)) return;
      if (target === document.documentElement) return; // 拖捲軸
      onClose();
    };
    document.addEventListener("pointerdown", handlePointerDown);
    return () => document.removeEventListener("pointerdown", handlePointerDown);
  }, [busy, onClose]);

  const update = <K extends keyof QuestionDraft>(key: K, value: QuestionDraft[K]) =>
    setDraft((previous) => ({ ...previous, [key]: value }));

  const upload = async (file: File | undefined) => {
    if (!file || uploading || locked || loading || loadFailed || saving) return;
    setError("");
    setUploading(true);
    try {
      const result = await api.uploadImage(file);
      update("img", result.image_id);
      setImageKind(result.image_kind ?? "");
    } catch {
      setError("圖片上傳失敗。請確認圖片大小，或換一張 JPG、PNG 再試。");
    } finally {
      setUploading(false);
    }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (missingLanguage) {
      setError("請先選擇語言。");
      return;
    }
    const q = draft.q.trim();
    if (!q || (!isOffMenu && !draft.category) || saving || locked || uploading || loading || loadFailed) return;
    setError("");
    setSaving(true);
    try {
      await onSave({ ...draft, q }, baseline);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "儲存失敗，請稍後再試。");
    } finally {
      setSaving(false);
    }
  };

  const disabled = saving || locked || loading || loadFailed;
  const chooseLanguage = (next: KnowledgeLanguage | "") => {
    setLanguage(next);
    setError("");
    const kept = categories.find((option) => option.id === draft.category);
    if (kept?.language && kept.language !== next) update("category", "");
  };
  const closure = categoryClosure(draft.category);
  const fieldClass = "grid gap-1 text-sm font-medium text-content";

  return (
    <aside ref={panel} aria-labelledby="question-editor-heading" className="min-w-0 border-t border-border bg-surface-raised xl:w-[clamp(17rem,29%,24rem)] xl:shrink-0 xl:overflow-y-auto xl:border-l xl:border-t-0">
      <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
        <h2 ref={heading} id="question-editor-heading" tabIndex={-1} className="text-base font-semibold outline-none">
          {row ? "編輯題目" : "新增題目"}
        </h2>
        <button type="button" className="btn btn-ghost h-8 w-8 justify-center p-0" onClick={onClose} disabled={saving}
          aria-label="關閉" title="關閉">
          <span aria-hidden="true" className="material-symbols-outlined text-[1.25rem]">close</span>
        </button>
      </div>
      <form onSubmit={submit} className="space-y-4 p-4">
        {loading && <p role="status" className="text-sm text-content-muted">正在讀取題目…</p>}
        {loadFailed && <p role="alert" className="text-sm text-danger">讀不到題目，請關閉後再開一次。</p>}
        {isOffMenu && <p className="text-sm text-content-muted">這題還沒放進分類。可直接修改內容，或選擇分類放進選單。</p>}
        {needsLanguage && (
          <div className="grid gap-1">
            <label className={fieldClass}>語言
              <select className="input w-full" aria-required="true" value={language} disabled={disabled}
                aria-describedby={missingLanguage ? "question-language-hint" : undefined}
                onChange={(event) => chooseLanguage(event.target.value as KnowledgeLanguage | "")}>
                <option value="">選擇語言</option>
                {Object.entries(KNOWLEDGE_LANGUAGE_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </label>
            {/* 選了語言後不再加說明：沒有語言資料夾的專案會列出全部分類，寫「只列出這個語言的分類」反而誤導（VH-446）。 */}
            {missingLanguage && (
              <p id="question-language-hint" className="text-xs text-content-muted">先選語言，才能填寫題目。</p>
            )}
          </div>
        )}
        <fieldset disabled={disabled || missingLanguage} className="space-y-4">
          <label className={fieldClass}>問題
            <textarea className="input w-full resize-y" rows={2} required value={draft.q} onChange={(event) => update("q", event.target.value)} />
          </label>
          <label className={fieldClass}>答案
            <textarea className="input w-full resize-y" rows={5} value={draft.a} onChange={(event) => update("a", event.target.value)} />
          </label>
          <div className="space-y-2">
            <p className="text-sm font-medium text-content">圖片</p>
            {draft.img && <QaImagePreview imageId={draft.img} alt="題目的圖片" />}
            <div
              className="grid gap-2 rounded-lg border border-dashed border-border px-3 py-3 text-sm text-content-muted"
              onDragOver={(event) => { event.preventDefault(); event.stopPropagation(); }}
              onDragEnter={(event) => event.stopPropagation()}
              onDragLeave={(event) => event.stopPropagation()}
              onDrop={(event) => {
                event.preventDefault();
                event.stopPropagation();
                void upload(event.dataTransfer.files[0]);
              }}
            >
              <p>可把圖片拖到這裡</p>
              <div className="flex flex-wrap gap-2">
                <input ref={imageInput} type="file" accept="image/*" hidden onChange={(event) => {
                  void upload(event.currentTarget.files?.[0]);
                  event.currentTarget.value = "";
                }} />
                <button type="button" className="btn btn-ghost" disabled={uploading} onClick={() => imageInput.current?.click()}>
                  {uploading ? "圖片上傳中…" : draft.img ? "更換圖片" : "上傳圖片"}
                </button>
                {draft.img && <button type="button" className="btn btn-ghost" disabled={uploading} onClick={() => {
                  update("img", "");
                  setImageKind("");
                }}>移除圖片</button>}
              </div>
            </div>
          </div>
          <label className={fieldClass}>圖片類型
            <select className="input w-full" value={imageKind} disabled aria-describedby="question-image-kind-hint">
              {Object.entries(IMAGE_KIND_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </label>
          <p id="question-image-kind-hint" className="text-xs text-content-muted">手動調整圖片類型之後開放。</p>
          <div className="grid gap-1">
            <label className={fieldClass}>網址
              <input className="input w-full" inputMode="url" placeholder="https://example.com"
                aria-describedby="question-url-hint" value={draft.url}
                onChange={(event) => update("url", event.target.value)} />
            </label>
            <p id="question-url-hint" className="text-xs text-content-muted">
              選填。AI 用這題回答時，會在回覆下方附上「開啟相關連結」按鈕。
            </p>
          </div>
          <label className={fieldClass}>分類
            <select className="input w-full" required={!isOffMenu} value={draft.category} onChange={(event) => update("category", event.target.value)}>
              {(!draft.category || isOffMenu) && <option value="">選擇分類</option>}
              {categoryChoices.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-2 text-sm font-medium text-content">
            <input type="checkbox" className="accent-primary" checked={!draft.hidden} disabled={Boolean(closure)}
              onChange={(event) => update("hidden", !event.target.checked)} />
            前台顯示
          </label>
          <p className="text-xs text-content-muted">
            {closure ? `${closure}。重新打開後，這題會沿用原來的設定。` : "關閉後，訪客的快速選單不會顯示這題，AI 回答時仍可查到。"}
          </p>
        </fieldset>
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <div className="flex flex-wrap gap-2 border-t border-border pt-3">
          <button type="submit" className="btn btn-primary" disabled={disabled || uploading || (!missingLanguage && (!draft.q.trim() || (!isOffMenu && !draft.category)))}>
            {saving ? "儲存中…" : "儲存"}
          </button>
          {row && <button type="button" className="btn btn-ghost" onClick={onTest} disabled={saving || locked}>▶ 測試</button>}
          {onMount && <button type="button" className="btn btn-ghost" onClick={onMount} disabled={disabled || uploading}>也放到其他分類</button>}
          {onDetach && <button type="button" className="btn btn-ghost" onClick={onDetach} disabled={disabled || uploading}>從這個分類移除</button>}
          {row && !isOffMenu && <button type="button" className="btn btn-ghost text-danger" onClick={onDelete} disabled={disabled || uploading}>刪除這題</button>}
          {isOffMenu && <button type="button" className="btn btn-ghost" onClick={onOpenDocument} disabled={saving}>開啟來源文件</button>}
        </div>
      </form>
    </aside>
  );
}
