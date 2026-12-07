import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";

import SessionDateRangePicker from "./SessionDateRangePicker";

const TODAY = "2026-12-07";

function Harness({ onChange = vi.fn() }: { onChange?: (from: string, to: string) => void }) {
  const [range, setRange] = useState({ from: "", to: "" });
  return (
    <>
      <SessionDateRangePicker
        from={range.from}
        to={range.to}
        today={TODAY}
        onChange={(from, to) => {
          setRange({ from, to });
          onChange(from, to);
        }}
      />
      <span data-testid="value">{`${range.from}|${range.to}`}</span>
      <button type="button">outside</button>
    </>
  );
}

function open() {
  fireEvent.click(screen.getByRole("button", { name: /選擇起迄日期/ }));
}

describe("SessionDateRangePicker (VH-451)", () => {
  it("picks a range with two clicks, defaulting to 00:00 and 23:59", () => {
    render(<Harness />);
    open();
    fireEvent.click(screen.getByRole("button", { name: "2026-12-03" }));
    expect(screen.getByTestId("value").textContent).toBe("2026-12-03T00:00|2026-12-03T23:59");
    expect(screen.getByText("再點一天作為結束日。")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "2026-12-01" }));
    expect(screen.getByTestId("value").textContent).toBe("2026-12-01T00:00|2026-12-03T23:59");
  });

  it("lets the hours and minutes be changed after picking days", () => {
    render(<Harness />);
    open();
    fireEvent.click(screen.getByRole("button", { name: "2026-12-01" }));
    fireEvent.click(screen.getByRole("button", { name: "2026-12-02" }));
    fireEvent.change(screen.getByLabelText("起始時分"), { target: { value: "08:30" } });
    fireEvent.change(screen.getByLabelText("結束時分"), { target: { value: "18:05" } });
    expect(screen.getByTestId("value").textContent).toBe("2026-12-01T08:30|2026-12-02T18:05");
  });

  it("disables days after today and older than 6 months", () => {
    render(<Harness />);
    open();
    expect((screen.getByRole("button", { name: "2026-12-08" }) as HTMLButtonElement).disabled).toBe(true);
    for (let i = 0; i < 6; i += 1) fireEvent.click(screen.getByRole("button", { name: "上個月" }));
    expect(screen.getByText("2026 年 6 月")).toBeTruthy();
    expect((screen.getByRole("button", { name: "2026-06-06" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "2026-06-07" }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole("button", { name: "上個月" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("offers today, last 7 days and last 30 days", () => {
    render(<Harness />);
    open();
    fireEvent.click(screen.getByRole("button", { name: "今天" }));
    expect(screen.getByTestId("value").textContent).toBe("2026-12-07T00:00|2026-12-07T23:59");
    fireEvent.click(screen.getByRole("button", { name: "近 7 天" }));
    expect(screen.getByTestId("value").textContent).toBe("2026-12-01T00:00|2026-12-07T23:59");
    fireEvent.click(screen.getByRole("button", { name: "近 30 天" }));
    expect(screen.getByTestId("value").textContent).toBe("2026-11-08T00:00|2026-12-07T23:59");
  });

  it("clears the dates and closes on an outside click or Escape", () => {
    render(<Harness />);
    open();
    fireEvent.click(screen.getByRole("button", { name: "今天" }));
    fireEvent.click(screen.getByRole("button", { name: "清除日期" }));
    expect(screen.getByTestId("value").textContent).toBe("|");

    fireEvent.mouseDown(screen.getByRole("button", { name: "outside" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    open();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("shows the chosen range on the trigger", () => {
    render(<SessionDateRangePicker from="2026-12-01T00:00" to="2026-12-07T23:59" today={TODAY} onChange={vi.fn()} />);
    expect(screen.getByRole("button", { name: "2026/12/01 00:00 – 2026/12/07 23:59" })).toBeTruthy();
  });

  it("returns focus to the trigger after Escape or Done", () => {
    render(<Harness />);
    open();
    screen.getByRole("button", { name: "2026-12-03" }).focus();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(document.activeElement).toBe(screen.getByRole("button", { name: /選擇起迄日期/ }));

    open();
    fireEvent.click(screen.getByRole("button", { name: "完成" }));
    expect(document.activeElement).toBe(screen.getByRole("button", { name: /選擇起迄日期/ }));
  });

  it("keeps focus where it is when Escape is pressed after tabbing away", () => {
    render(<Harness />);
    open();
    const outside = screen.getByRole("button", { name: "outside" });
    outside.focus();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(outside);
  });
});
