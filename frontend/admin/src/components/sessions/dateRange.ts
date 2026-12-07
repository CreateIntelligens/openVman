/**
 * 對話紀錄的起迄區間（VH-451）。規則與 Brain `routes/sessions.py` 的 `_history_range` 一致：
 * 起迄都在近 6 個月內、不晚於今天，起迄最長 3 個月；月份以日曆月計，「今天」以台北時間算。
 * 日期一律是 `YYYY-MM-DD` 字串，起迄值是 `YYYY-MM-DDTHH:MM`（後端接受的格式，不含秒）。
 */

export const HISTORY_MAX_MONTHS = 6;
export const RANGE_MAX_MONTHS = 3;
export const DEFAULT_START_TIME = "00:00";
export const DEFAULT_END_TIME = "23:59";

const DAY_PATTERN = /^(\d{4})-(\d{2})-(\d{2})$/;
const VALUE_PATTERN = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2})?$/;

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function daysInMonth(year: number, month: number): number {
  return new Date(Date.UTC(year, month, 0)).getUTCDate();
}

export function formatDay(year: number, month: number, day: number): string {
  return `${year}-${pad(month)}-${pad(day)}`;
}

export function parseDay(day: string): { year: number; month: number; day: number } {
  const match = DAY_PATTERN.exec(day);
  if (!match) throw new Error(`invalid day: ${day}`);
  return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) };
}

/** 台北時間的今天；後端也用台北時間判斷，瀏覽器在別的時區也不會差一天。 */
export function taipeiToday(now: Date = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(now);
  const get = (type: string) => parts.find((part) => part.type === type)?.value ?? "";
  return `${get("year")}-${get("month")}-${get("day")}`;
}

/** 同一天往後（負數往前）N 個月，月底對齊：3/31 往前一個月是 2/28 或 2/29。 */
export function shiftMonths(day: string, months: number): string {
  const parsed = parseDay(day);
  const index = parsed.year * 12 + parsed.month - 1 + months;
  const year = Math.floor(index / 12);
  const month = index - year * 12 + 1;
  return formatDay(year, month, Math.min(parsed.day, daysInMonth(year, month)));
}

export function shiftDays(day: string, days: number): string {
  const parsed = parseDay(day);
  const date = new Date(Date.UTC(parsed.year, parsed.month - 1, parsed.day + days));
  return formatDay(date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate());
}

/** 最早能選的那天（近 6 個月）。 */
export function earliestDay(today: string): string {
  return shiftMonths(today, -HISTORY_MAX_MONTHS);
}

export function isSelectableDay(day: string, today: string): boolean {
  return day >= earliestDay(today) && day <= today;
}

export function splitValue(value: string): { day: string; time: string } | null {
  const match = VALUE_PATTERN.exec(value);
  return match ? { day: match[1], time: match[2] } : null;
}

export function joinValue(day: string, time: string): string {
  return `${day}T${time}`;
}

export type QuickRange = "today" | "last7" | "last30";

export const QUICK_RANGES: { key: QuickRange; label: string; days: number }[] = [
  { key: "today", label: "今天", days: 1 },
  { key: "last7", label: "近 7 天", days: 7 },
  { key: "last30", label: "近 30 天", days: 30 },
];

/** 快速選項：含今天往回數 N 天，起日 00:00、迄日 23:59。 */
export function quickRange(key: QuickRange, today: string): { from: string; to: string } {
  const days = QUICK_RANGES.find((range) => range.key === key)?.days ?? 1;
  return {
    from: joinValue(shiftDays(today, -(days - 1)), DEFAULT_START_TIME),
    to: joinValue(today, DEFAULT_END_TIME),
  };
}

/**
 * 區間不能送出的原因；可以送出時回 null。只給一端或都不給也可以送出：後端會補成最長 3 個月。
 * 這裡擋的是使用者看得到的錯，後端（VH-453）仍會再驗一次。
 */
export function rangeError(from: string, to: string, today: string): string | null {
  const start = from ? splitValue(from) : null;
  const end = to ? splitValue(to) : null;
  if ((from && !start) || (to && !end)) return "日期格式不正確，請重新選擇";
  const earliest = earliestDay(today);
  for (const boundary of [start, end]) {
    if (boundary && (boundary.day < earliest || boundary.day > today)) {
      return "只能查詢近 6 個月內的對話";
    }
  }
  if (start && end) {
    if (`${end.day}T${end.time}` < `${start.day}T${start.time}`) {
      return "結束時間不能早於起始時間";
    }
    if (end.day > shiftMonths(start.day, RANGE_MAX_MONTHS)) {
      return "起迄區間最長 3 個月，請縮短範圍";
    }
  }
  return null;
}
