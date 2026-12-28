import { useState, useEffect, useMemo, type RefObject } from "react";
import { useQaNodes, type QaNode } from "../../hooks/useQaNodes";

interface QuickQaPanelProps {
  open: boolean;
  onClose: () => void;
  onSelectQuestion: (question: string) => void;
  /** 開關按鈕：點它不算「點外面」，不然按一下會先關再開。 */
  toggleRef?: RefObject<HTMLElement | null>;
}

/**
 * 對話輸入框上方展開的快速問答（VH-454）。跟前台的 QuickQaPanel 一樣，
 * 從輸入框往上展開，不蓋住整個畫面；按 ×、Esc、點面板外面或選了一題就收起。
 */
/** 面板下緣與輸入框的間距（mb-2）加上離畫面頂端留的一點空隙，單位 px。 */
const PANEL_GAP = 16;
/** 往上展開至少要放得下標題列加一列項目；不夠就改成貼在頁首下方、蓋在輸入框上。 */
const PANEL_MIN_HEIGHT = 120;
/** 改成貼在頁首下方時，離頁首與畫面底部各留的空隙，單位 px。 */
const OVERLAY_MARGIN = 8;

type PanelPlacement =
  | { kind: "above"; maxHeight: number }
  | { kind: "overlay"; top: number; left: number; width: number; maxHeight: number };

/**
 * 面板上緣不能超過頁首下緣（VH-479：最大字級時標題列與 × 被頁首蓋掉一半）。輸入框上方
 * 夠放就往上展開，高度以實際空間為上限；連最小高度都放不下（視窗很矮、字級很大）時，
 * 改成固定在頁首下方的畫面內，寧可蓋住輸入框，也不讓標題列與 × 被頁首蓋住。
 */
export function placePanel(anchor: DOMRect, ceiling: number, viewportHeight: number): PanelPlacement {
  const spaceAbove = anchor.top - ceiling - PANEL_GAP;
  if (spaceAbove >= PANEL_MIN_HEIGHT) return { kind: "above", maxHeight: spaceAbove };
  const top = ceiling + OVERLAY_MARGIN;
  return {
    kind: "overlay",
    top,
    left: anchor.left,
    width: anchor.width,
    maxHeight: Math.max(0, viewportHeight - top - OVERLAY_MARGIN),
  };
}

export default function QuickQaPanel({ open, onClose, onSelectQuestion, toggleRef }: QuickQaPanelProps) {
  const { nodesTree, loading, error, fetchTree } = useQaNodes();
  const [currentPath, setCurrentPath] = useState<QaNode[]>([]);
  const [panel, setPanel] = useState<HTMLDivElement | null>(null);
  const [placement, setPlacement] = useState<PanelPlacement | null>(null);

  useEffect(() => {
    if (open) {
      setCurrentPath([]);
      void fetchTree();
    }
  }, [open, fetchTree]);

  useEffect(() => {
    if (!open || !panel) return;
    panel.focus();
    const handlePointerDown = (event: PointerEvent) => {
      const target = event.target as Node | null;
      if (!target || panel.contains(target) || toggleRef?.current?.contains(target)) return;
      onClose();
    };
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      onClose();
      toggleRef?.current?.focus();
    };
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [onClose, open, panel, toggleRef]);

  // 面板往上展開：高度上限要看輸入框上方實際剩多少空間，不然手機橫放、
  // 草稿打了好幾行時，面板頂端（標題列與前幾項）會超出畫面、捲不到。
  useEffect(() => {
    if (!open || !panel) return;
    const anchor = panel.parentElement;
    if (!anchor) return;
    const update = () => {
      const topBar = document.querySelector("[data-app-topbar]");
      const ceiling = topBar ? Math.max(0, topBar.getBoundingClientRect().bottom) : 0;
      setPlacement(placePanel(anchor.getBoundingClientRect(), ceiling, window.innerHeight));
    };
    update();
    window.addEventListener("resize", update);
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    observer?.observe(anchor);
    return () => {
      window.removeEventListener("resize", update);
      observer?.disconnect();
    };
  }, [open, panel]);

  const currentNode = useMemo(() => {
    if (currentPath.length === 0) return null;
    return currentPath[currentPath.length - 1];
  }, [currentPath]);

  const currentSubNodes = useMemo(() => {
    if (!currentNode) return nodesTree;
    return currentNode.children ?? [];
  }, [currentNode, nodesTree]);

  const currentQuestions = useMemo(() => {
    if (!currentNode) return [];
    return (currentNode.qa_entries ?? []).filter((e) => !e.hidden);
  }, [currentNode]);

  const currentTitle = useMemo(() => {
    if (!currentNode) return "快速問答分類";
    return currentNode.label || currentNode.node_id;
  }, [currentNode]);

  if (!open) return null;

  const handleEnterNode = (node: QaNode) => {
    setCurrentPath((prev) => [...prev, node]);
  };

  const handleGoBack = () => {
    setCurrentPath((prev) => prev.slice(0, -1));
  };

  const handleClose = () => {
    onClose();
    toggleRef?.current?.focus();
  };

  const handleSelect = (rawQuestion: string) => {
    const topic = (currentNode?.label || currentNode?.node_id || "").trim();
    const message = topic ? `${topic} ${rawQuestion}` : rawQuestion;

    onSelectQuestion(message);
    onClose();
  };

  return (
    <div
      ref={setPanel}
      id="quick-qa-panel"
      role="dialog"
      aria-labelledby="quick-qa-panel-title"
      tabIndex={-1}
      style={
        placement === null ? undefined
          : placement.kind === "above" ? { maxHeight: `min(60vh, 28rem, ${placement.maxHeight}px)` }
          : {
            position: "fixed", top: placement.top, bottom: "auto", left: placement.left, right: "auto",
            width: placement.width, marginBottom: 0, maxHeight: `${placement.maxHeight}px`,
          }
      }
      className="absolute bottom-full left-0 right-0 z-20 mb-2 flex max-h-[min(60vh,28rem)] flex-col overflow-hidden rounded-xl border border-border bg-surface-raised shadow-lg focus:outline-none"
    >
      <div className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-border bg-surface px-4">
        <div className="flex min-w-0 items-center gap-3">
          {currentPath.length > 0 ? (
            <button
              type="button"
              onClick={handleGoBack}
              className="flex shrink-0 items-center gap-1 text-xs font-semibold text-primary hover:underline"
            >
              <span aria-hidden="true" className="material-symbols-outlined text-[1rem]">arrow_back</span>
              返回上一層
            </button>
          ) : (
            <span aria-hidden="true" className="material-symbols-outlined text-primary text-[1.25rem]">help_center</span>
          )}
          <h3 id="quick-qa-panel-title" className="card-title truncate">{currentTitle}</h3>
        </div>
        <button
          type="button"
          onClick={handleClose}
          aria-label="收起快速問答"
          title="收起快速問答"
          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-content-muted hover:bg-surface-sunken hover:text-content"
        >
          <span aria-hidden="true" className="material-symbols-outlined text-[1.25rem]">close</span>
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-4">
        {loading && (
          <div className="flex h-32 items-center justify-center text-sm text-content-muted">
            <span aria-hidden="true" className="material-symbols-outlined animate-spin text-[1.5rem] mr-2">progress_activity</span>
            正在載入問答分類...
          </div>
        )}

        {error && (
          <div className="flex h-32 flex-col items-center justify-center text-center text-sm text-danger">
            <p className="mb-3">{error}</p>
            <button
              type="button"
              onClick={() => void fetchTree()}
              className="rounded-lg bg-primary px-4 py-1.5 text-xs font-medium text-content-inverse hover:opacity-90"
            >
              重新整理
            </button>
          </div>
        )}

        {!loading && !error && currentSubNodes.length === 0 && currentQuestions.length === 0 && (
          <div className="flex h-32 items-center justify-center text-sm text-content-muted">
            此分類尚無問答內容
          </div>
        )}

        {!loading && !error && (
          <div className="grid gap-2 sm:grid-cols-2">
            {currentSubNodes.map((node) => (
              <button
                key={node.node_id}
                type="button"
                onClick={() => handleEnterNode(node)}
                className="flex items-center justify-between gap-2 rounded-xl border border-border bg-surface px-4 py-3 text-left font-medium text-content transition-all hover:border-primary/50 hover:bg-primary/5 hover:shadow-xs"
              >
                <div className="flex min-w-0 items-center gap-3">
                  <span aria-hidden="true" className="material-symbols-outlined text-primary text-[1.25rem]">folder</span>
                  <span className="truncate text-sm">{node.label || node.node_id}</span>
                </div>
                <span aria-hidden="true" className="material-symbols-outlined text-content-subtle text-[1rem]">chevron_right</span>
              </button>
            ))}

            {currentQuestions.map((qa, idx) => (
              <button
                key={`${qa.question}-${idx}`}
                type="button"
                onClick={() => handleSelect(qa.question)}
                className="flex items-center gap-3 rounded-xl border border-border bg-surface px-4 py-3 text-left font-normal text-content transition-all hover:border-primary/50 hover:bg-primary/5 hover:shadow-xs"
              >
                <span aria-hidden="true" className="material-symbols-outlined text-content-subtle text-[1.125rem]">help</span>
                <span className="text-sm leading-relaxed">{qa.question}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
