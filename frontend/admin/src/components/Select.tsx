import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from "react";

import { fixedOption, type SelectOption } from "./selectOptions";

export type { SelectOption } from "./selectOptions";

interface SelectProps {
  value: string;
  options: SelectOption[];
  onChange: (value: string) => void;
  disabled?: boolean;
  className?: string;
  title?: string;
  placeholder?: string;
  ariaLabel?: string;
  /**
   * 欄位名稱。給了就顯示在觸發器內選中值的前面，省掉外面那行標題；
   * 下拉打開時標題也會出現在選項清單上方。
   */
  label?: string;
}

const LIST_MAX_HEIGHT_REM = 12.5;
// 空間再小也至少看得到幾個選項；清單本身可以捲動。
const LIST_MIN_HEIGHT_REM = 6;
const LIST_EDGE_GAP_REM = 0.5;
const PREFER_BELOW_MIN_ROOM_REM = 13.75;

/**
 * 按鈕上下各有多少空間。不能只看視窗：清單會被外層的 overflow 裁掉，
 * 例如手機上文件頁的語言選單，往上開就被頁首切掉，前兩個選項按不到。
 */
function roomAround(element: HTMLElement): { above: number; below: number } {
  let top = 0;
  let bottom = window.innerHeight;
  for (let parent = element.parentElement; parent; parent = parent.parentElement) {
    const { overflowY } = getComputedStyle(parent);
    if (overflowY && overflowY !== "visible") {
      const box = parent.getBoundingClientRect();
      top = Math.max(top, box.top);
      bottom = Math.min(bottom, box.bottom);
    }
  }
  const rect = element.getBoundingClientRect();
  return { above: rect.top - top, below: bottom - rect.bottom };
}

export default function Select({
  value,
  options,
  onChange,
  disabled = false,
  className = "",
  title,
  placeholder,
  ariaLabel,
  label,
}: SelectProps) {
  const getOptionClassName = (optionValue: string, index: number) => {
    if (optionValue === value) {
      return "bg-primary/15 text-primary font-semibold";
    }
    if (index === focusedIndex) {
      return "bg-surface-sunken text-content";
    }
    return "text-content-muted hover:bg-surface-sunken ";
  };
  const [open, setOpen] = useState(false);
  const [dropUp, setDropUp] = useState(false);
  const [listMaxHeightRem, setListMaxHeightRem] = useState(LIST_MAX_HEIGHT_REM);
  const [focusedIndex, setFocusedIndex] = useState(-1);
  const containerRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const typeaheadRef = useRef({ value: "", time: 0 });
  const listboxId = useId();

  const fixed = fixedOption(options, value);
  const isFixed = fixed !== null;
  const selectedOption = fixed ?? options.find((o) => o.value === value);
  const displayLabel = selectedOption?.label ?? placeholder ?? "";
  const isSelectedOutOfScope = selectedOption?.in_project_scope === false;

  const openDropdown = () => {
    if (disabled) return;
    const idx = selectedOption ? options.indexOf(selectedOption) : 0;
    setFocusedIndex(idx >= 0 ? idx : 0);
    if (containerRef.current) {
      const rootFontSize = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
      const { above, below } = roomAround(containerRef.current);
      const opensUp = below < PREFER_BELOW_MIN_ROOM_REM * rootFontSize && above > below;
      setDropUp(opensUp);
      const roomRem = (opensUp ? above : below) / rootFontSize - LIST_EDGE_GAP_REM;
      setListMaxHeightRem(Math.max(LIST_MIN_HEIGHT_REM, Math.min(LIST_MAX_HEIGHT_REM, roomRem)));
    }
    setOpen(true);
  };

  useEffect(() => {
    if (!open) return;
    if (isFixed) {
      setOpen(false);
      return;
    }
    const handleClickOutside = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, [open, isFixed]);

  useLayoutEffect(() => {
    if (!open || !listRef.current) return;
    const element = listRef.current.querySelectorAll<HTMLElement>(
      '[role="option"]',
    )[focusedIndex];
    element?.scrollIntoView?.({ block: "nearest" });
  }, [open, focusedIndex]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (disabled) return;
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (open && focusedIndex >= 0) {
        onChange(options[focusedIndex].value);
        setOpen(false);
      } else {
        openDropdown();
      }
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!open) {
        openDropdown();
      } else {
        setFocusedIndex((prev) => Math.min(prev + 1, options.length - 1));
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (open) setFocusedIndex((prev) => Math.max(prev - 1, 0));
    } else if (e.key === "Escape") {
      // 清單開著時 Esc 只關清單；不擋的話外層原生 dialog 會一起收到關閉要求，整份表單跟著消失。
      if (open) {
        e.preventDefault();
        e.stopPropagation();
        setOpen(false);
      }
    } else if (e.key === "Home" || e.key === "End") {
      e.preventDefault();
      if (!open) openDropdown();
      setFocusedIndex(e.key === "Home" ? 0 : options.length - 1);
    } else if (e.key === "Tab") {
      setOpen(false);
    } else if (e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const now = Date.now();
      const prefix =
        now - typeaheadRef.current.time > 700
          ? e.key
          : `${typeaheadRef.current.value}${e.key}`;
      typeaheadRef.current = { value: prefix, time: now };
      const matchIndex = options.findIndex((option) =>
        option.label.toLocaleLowerCase().startsWith(prefix.toLocaleLowerCase()),
      );
      if (matchIndex >= 0) {
        e.preventDefault();
        if (!open) openDropdown();
        setFocusedIndex(matchIndex);
      }
    }
  };

  const selectedContent = (
    <span className={`truncate ${isSelectedOutOfScope ? "text-danger" : ""}`}>
      {label && (
        <span className="mr-1.5 text-content-subtle font-normal">{label}</span>
      )}
      {displayLabel}
      {isSelectedOutOfScope && (
        <span className="ml-1 text-xs text-danger font-normal">
          （不在專案範圍內，一般使用者無法使用）
        </span>
      )}
    </span>
  );

  if (isFixed) {
    return (
      <div
        className={`relative ${className}`}
        title={title}
        role="group"
        aria-label={ariaLabel ?? title ?? placeholder}
      >
        {/* 補上按鈕上下細線占的高度，切換呈現方式時版面才不會跳動。 */}
        <div className="flex min-h-[2.375rem] items-center px-3 py-2 text-sm font-medium text-content">
          {selectedContent}
        </div>
      </div>
    );
  }

  return (
    <div ref={containerRef} className={`relative ${className}`} title={title}>
      <button
        type="button"
        role="combobox"
        aria-label={ariaLabel ?? title ?? placeholder ?? "選擇選項"}
        aria-expanded={open}
        aria-controls={listboxId}
        aria-haspopup="listbox"
        aria-activedescendant={
          open && focusedIndex >= 0
            ? `${listboxId}-option-${focusedIndex}`
            : undefined
        }
        onClick={() => (open ? setOpen(false) : openDropdown())}
        onKeyDown={handleKeyDown}
        disabled={disabled}
        className="w-full flex items-center justify-between gap-2 bg-surface-raised text-content border border-border rounded-lg px-3 py-2 text-sm font-medium cursor-pointer text-left focus:outline-none focus:ring-1 focus:ring-primary/50 focus:border-primary/50 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
      >
        {selectedContent}
        <span className={`material-symbols-outlined text-[1rem] text-content-subtle transition-transform duration-200 shrink-0 ${open ? "rotate-180" : ""}`}>
          expand_more
        </span>
      </button>

      {open && (
        <div
          id={listboxId}
          ref={listRef}
          role="listbox"
          aria-label={ariaLabel ?? title ?? placeholder ?? "選擇選項"}
          style={{ maxHeight: `${listMaxHeightRem}rem` }}
          className={`absolute z-50 w-full min-w-[7.5rem] bg-surface-raised border border-border rounded-xl shadow-xl dark:shadow-[0_0.5rem_1.875rem_rgba(0,0,0,0.5)] overflow-y-auto py-1 ${dropUp ? "bottom-full mb-1" : "top-full mt-1"}`}
        >
          {label && (
            <div
              aria-hidden="true"
              className="px-3 pt-1 pb-1.5 text-xs font-semibold uppercase tracking-[0.08em] text-content-subtle"
            >
              {label}
            </div>
          )}
          {options.map((option, i) => {
            const isOutOfScope = option.in_project_scope === false;
            return (
              <div
                key={option.value}
                id={`${listboxId}-option-${i}`}
                role="option"
                aria-selected={option.value === value}
                onMouseDown={(e) => {
                  e.preventDefault();
                  onChange(option.value);
                  setOpen(false);
                }}
                onMouseEnter={() => setFocusedIndex(i)}
                className={`w-full text-left px-3 py-2 text-sm transition-colors cursor-pointer ${
                  isOutOfScope
                    ? option.value === value
                      ? "bg-danger/15 text-danger font-semibold"
                      : i === focusedIndex
                        ? "bg-surface-sunken text-danger"
                        : "text-danger hover:bg-surface-sunken"
                    : getOptionClassName(option.value, i)
                }`}
              >
                <span>{option.label}</span>
                {isOutOfScope && (
                  <span className="ml-1 text-xs text-danger font-normal">
                    （不在專案範圍內，一般使用者無法使用）
                  </span>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
