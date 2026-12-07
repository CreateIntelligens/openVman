import { useEffect, useId, useMemo, useRef, useState } from "react";

import {
  DEFAULT_END_TIME,
  DEFAULT_START_TIME,
  QUICK_RANGES,
  earliestDay,
  formatDay,
  isSelectableDay,
  joinValue,
  parseDay,
  quickRange,
  splitValue,
  taipeiToday,
} from "./dateRange";

const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];

interface Props {
  /** `YYYY-MM-DDTHH:MM` 或空字串。 */
  from: string;
  to: string;
  onChange: (from: string, to: string) => void;
  /** 測試用；預設台北時間的今天。 */
  today?: string;
  invalid?: boolean;
  describedBy?: string;
}

function displayValue(value: string): string {
  const parts = splitValue(value);
  return parts ? `${parts.day.replace(/-/g, "/")} ${parts.time}` : "";
}

function monthKey(day: string): number {
  const { year, month } = parseDay(day);
  return year * 12 + month - 1;
}

function monthLabel(key: number): string {
  return `${Math.floor(key / 12)} 年 ${(key % 12) + 1} 月`;
}

/** 一個月的格子：前面補空白讓第一天對到星期幾，一週七格。 */
function monthCells(key: number): (string | null)[] {
  const year = Math.floor(key / 12);
  const month = (key % 12) + 1;
  const firstWeekday = new Date(Date.UTC(year, month - 1, 1)).getUTCDay();
  const total = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const cells: (string | null)[] = Array.from({ length: firstWeekday }, () => null);
  for (let day = 1; day <= total; day += 1) cells.push(formatDay(year, month, day));
  return cells;
}

/**
 * 對話紀錄的起迄區間（VH-451）：連點兩天選區間，可另外調時分（不含秒），
 * 沒調時分時起日 00:00、迄日 23:59；只能點近 6 個月內的日子，附快速選項。
 * 區間長度與先後的錯誤由頁面顯示並擋下「套用篩選」。
 */
export default function SessionDateRangePicker({
  from,
  to,
  onChange,
  today: todayProp,
  invalid = false,
  describedBy,
}: Props) {
  const today = todayProp ?? taipeiToday();
  const earliest = earliestDay(today);
  const start = splitValue(from);
  const end = splitValue(to);
  const [open, setOpen] = useState(false);
  // 點了第一天、還在等第二天時記住起日；選完一組區間就清掉。
  const [anchor, setAnchor] = useState<string | null>(null);
  const [viewMonth, setViewMonth] = useState(() => monthKey(end?.day ?? start?.day ?? today));
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelId = useId();

  useEffect(() => {
    if (!open) return;
    const handlePointer = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const handleKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      // 焦點還在日曆裡才送回觸發按鈕；使用者已經 Tab 到別的欄位時只關日曆，不搶焦點。
      if (rootRef.current?.contains(document.activeElement)) closeAndFocusTrigger();
      else setOpen(false);
    };
    document.addEventListener("mousedown", handlePointer);
    document.addEventListener("keydown", handleKey);
    return () => {
      document.removeEventListener("mousedown", handlePointer);
      document.removeEventListener("keydown", handleKey);
    };
  }, [open]);

  // Escape 與「完成」關掉面板時，原本聚焦的日期或時間欄位會消失；焦點送回觸發按鈕，
  // 鍵盤使用者不用重新 Tab 回篩選表單。點外面關閉時使用者已經點了別處，不搶焦點。
  function closeAndFocusTrigger() {
    setOpen(false);
    triggerRef.current?.focus();
  }

  const toggle = () => {
    if (!open) {
      setAnchor(null);
      setViewMonth(monthKey(end?.day ?? start?.day ?? today));
    }
    setOpen(!open);
  };

  const pickDay = (day: string) => {
    if (anchor === null) {
      // 第一下：先當成單日區間，只點一下也是完整的一天。
      setAnchor(day);
      onChange(
        joinValue(day, start?.time ?? DEFAULT_START_TIME),
        joinValue(day, end?.time ?? DEFAULT_END_TIME),
      );
      return;
    }
    const [first, last] = day < anchor ? [day, anchor] : [anchor, day];
    setAnchor(null);
    onChange(
      joinValue(first, start?.time ?? DEFAULT_START_TIME),
      joinValue(last, end?.time ?? DEFAULT_END_TIME),
    );
  };

  const changeTime = (which: "from" | "to", time: string) => {
    if (!time) return;
    if (which === "from" && start) onChange(joinValue(start.day, time), to);
    if (which === "to" && end) onChange(from, joinValue(end.day, time));
  };

  const cells = useMemo(() => monthCells(viewMonth), [viewMonth]);
  const minMonth = monthKey(earliest);
  const maxMonth = monthKey(today);
  const rangeStart = anchor ?? start?.day;
  const rangeEnd = anchor ? null : end?.day;
  const label = from || to
    ? `${displayValue(from) || "不限"} – ${displayValue(to) || "不限"}`
    : "";

  return (
    <div ref={rootRef} className="relative">
      <button
        ref={triggerRef}
        type="button"
        onClick={toggle}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-invalid={invalid || undefined}
        aria-describedby={describedBy}
        className={`input flex w-full items-center gap-2 text-left ${invalid ? "border-danger" : ""}`}
      >
        <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem] text-content-subtle">
          calendar_month
        </span>
        <span className={`min-w-0 flex-1 truncate ${label ? "" : "text-content-placeholder"}`}>
          {label || "選擇起迄日期（預設近 3 個月）"}
        </span>
      </button>

      {open && (
        <div
          id={panelId}
          role="dialog"
          aria-label="選擇起迄時間"
          className="absolute left-0 z-30 mt-2 w-[min(22rem,calc(100vw-2rem))] rounded-lg border border-border bg-surface-overlay p-4 shadow-lg"
        >
          <div className="mb-3 flex flex-wrap gap-2">
            {QUICK_RANGES.map((range) => (
              <button
                key={range.key}
                type="button"
                className="btn btn-ghost px-2.5 py-1 text-xs"
                onClick={() => {
                  const next = quickRange(range.key, today);
                  setAnchor(null);
                  onChange(next.from, next.to);
                  setViewMonth(monthKey(today));
                }}
              >
                {range.label}
              </button>
            ))}
          </div>

          <div className="mb-2 flex items-center justify-between">
            <button
              type="button"
              className="btn btn-ghost px-2 py-1"
              onClick={() => setViewMonth(viewMonth - 1)}
              disabled={viewMonth <= minMonth}
              aria-label="上個月"
            >
              <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">chevron_left</span>
            </button>
            <span className="text-sm font-semibold" aria-live="polite">{monthLabel(viewMonth)}</span>
            <button
              type="button"
              className="btn btn-ghost px-2 py-1"
              onClick={() => setViewMonth(viewMonth + 1)}
              disabled={viewMonth >= maxMonth}
              aria-label="下個月"
            >
              <span aria-hidden="true" className="material-symbols-outlined text-[1.125rem]">chevron_right</span>
            </button>
          </div>

          <div className="grid grid-cols-7 gap-1 text-center text-xs text-content-subtle" aria-hidden="true">
            {WEEKDAYS.map((weekday) => <span key={weekday}>{weekday}</span>)}
          </div>
          <div className="mt-1 grid grid-cols-7 gap-1">
            {cells.map((day, index) => {
              if (!day) return <span key={`blank-${index}`} />;
              const selectable = isSelectableDay(day, today);
              const isEdge = day === rangeStart || day === rangeEnd;
              const inRange = Boolean(rangeStart && rangeEnd && day > rangeStart && day < rangeEnd);
              return (
                <button
                  key={day}
                  type="button"
                  disabled={!selectable}
                  onClick={() => pickDay(day)}
                  aria-pressed={isEdge || inRange}
                  aria-label={`${day}${day === today ? "（今天）" : ""}`}
                  className={`h-9 rounded-md text-sm transition-colors disabled:cursor-not-allowed disabled:text-content-subtle/40 ${
                    isEdge
                      ? "bg-primary font-semibold text-content-inverse"
                      : inRange
                        ? "bg-primary/15 text-content"
                        : "text-content hover:bg-surface-sunken"
                  } ${day === today && !isEdge ? "ring-1 ring-primary/50" : ""}`}
                >
                  {parseDay(day).day}
                </button>
              );
            })}
          </div>
          <p className="mt-2 text-xs text-content-subtle">
            {anchor ? "再點一天作為結束日。" : "連點兩天選出區間；只能選近 6 個月內。"}
          </p>

          <div className="mt-3 grid grid-cols-2 gap-3">
            <label className="flex flex-col gap-1 text-xs text-content-subtle">
              起始時分
              <input
                type="time"
                value={start?.time ?? DEFAULT_START_TIME}
                disabled={!start}
                onChange={(event) => changeTime("from", event.target.value)}
                className="input"
              />
            </label>
            <label className="flex flex-col gap-1 text-xs text-content-subtle">
              結束時分
              <input
                type="time"
                value={end?.time ?? DEFAULT_END_TIME}
                disabled={!end}
                onChange={(event) => changeTime("to", event.target.value)}
                className="input"
              />
            </label>
          </div>

          <div className="mt-4 flex justify-end gap-2">
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => {
                setAnchor(null);
                onChange("", "");
              }}
              disabled={!from && !to}
            >
              清除日期
            </button>
            <button type="button" className="btn btn-primary" onClick={closeAndFocusTrigger}>
              完成
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
