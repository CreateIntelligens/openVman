import { describe, expect, it } from "vitest";

import {
  earliestDay,
  isSelectableDay,
  quickRange,
  rangeError,
  shiftDays,
  shiftMonths,
  taipeiToday,
} from "./dateRange";

const TODAY = "2026-12-07";

describe("session date range rules (VH-451)", () => {
  it("counts calendar months and clamps to the month's last day like the backend", () => {
    expect(shiftMonths("2026-12-07", -6)).toBe("2026-06-07");
    expect(shiftMonths("2026-05-31", -3)).toBe("2026-02-28");
    expect(shiftMonths("2026-11-30", 3)).toBe("2027-02-28");
    expect(shiftDays("2026-03-01", -1)).toBe("2026-02-28");
  });

  it("uses Taipei's date even when UTC is still on the previous day", () => {
    expect(taipeiToday(new Date("2026-12-06T17:30:00Z"))).toBe("2026-12-07");
  });

  it("allows only the last 6 months up to today", () => {
    expect(earliestDay(TODAY)).toBe("2026-06-07");
    expect(isSelectableDay("2026-06-07", TODAY)).toBe(true);
    expect(isSelectableDay("2026-06-06", TODAY)).toBe(false);
    expect(isSelectableDay("2026-12-08", TODAY)).toBe(false);
  });

  it("builds the quick ranges from 00:00 to 23:59, today included", () => {
    expect(quickRange("today", TODAY)).toEqual({ from: "2026-12-07T00:00", to: "2026-12-07T23:59" });
    expect(quickRange("last7", TODAY)).toEqual({ from: "2026-12-01T00:00", to: "2026-12-07T23:59" });
    expect(quickRange("last30", TODAY)).toEqual({ from: "2026-11-08T00:00", to: "2026-12-07T23:59" });
  });

  it("accepts empty, one-sided and valid ranges", () => {
    expect(rangeError("", "", TODAY)).toBeNull();
    expect(rangeError("2026-11-01T00:00", "", TODAY)).toBeNull();
    expect(rangeError("2026-09-07T00:00", "2026-12-07T23:59", TODAY)).toBeNull();
  });

  it("rejects ranges longer than 3 months", () => {
    expect(rangeError("2026-09-06T00:00", "2026-12-07T23:59", TODAY)).toBe(
      "起迄區間最長 3 個月，請縮短範圍",
    );
  });

  it("rejects days older than 6 months or after today, and reversed times", () => {
    expect(rangeError("2026-06-06T00:00", "2026-07-01T00:00", TODAY)).toBe("只能查詢近 6 個月內的對話");
    expect(rangeError("", "2026-12-08T00:00", TODAY)).toBe("只能查詢近 6 個月內的對話");
    expect(rangeError("2026-12-07T10:00", "2026-12-07T09:00", TODAY)).toBe("結束時間不能早於起始時間");
    expect(rangeError("garbage", "", TODAY)).toBe("日期格式不正確，請重新選擇");
  });
});
