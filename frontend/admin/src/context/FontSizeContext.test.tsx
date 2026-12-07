import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { readScoped, setStorageScope, writeScoped } from "../utils/scopedStorage";
import { FONT_SIZE_STORAGE_KEY, FontSizeProvider, useFontSize } from "./FontSizeContext";

let control: ReturnType<typeof useFontSize>;

function Probe() {
  control = useFontSize();
  return <span data-testid="level">{control.level}</span>;
}

function renderProvider() {
  return render(
    <FontSizeProvider>
      <Probe />
    </FontSizeProvider>,
  );
}

describe("FontSizeProvider (VH-447)", () => {
  beforeEach(() => {
    window.localStorage.clear();
    setStorageScope("account-1");
    document.documentElement.style.fontSize = "";
  });

  afterEach(() => {
    document.documentElement.style.fontSize = "";
  });

  it("starts at the original size and scales the whole page per step", () => {
    renderProvider();
    expect(screen.getByTestId("level").textContent).toBe("0");
    expect(document.documentElement.style.fontSize).toBe("");

    act(() => control.setLevel(2));
    expect(document.documentElement.style.fontSize).toBe("125%");
    act(() => control.setLevel(4));
    expect(document.documentElement.style.fontSize).toBe("150%");
    act(() => control.setLevel(0));
    expect(document.documentElement.style.fontSize).toBe("");
  });

  it("clamps to the five steps", () => {
    renderProvider();
    act(() => control.setLevel(9));
    expect(control.level).toBe(4);
    act(() => control.setLevel(-3));
    expect(control.level).toBe(0);
  });

  it("remembers the last step in this browser and restores it", () => {
    const { unmount } = renderProvider();
    act(() => control.setLevel(3));
    expect(readScoped(FONT_SIZE_STORAGE_KEY)).toBe("3");
    unmount();
    expect(document.documentElement.style.fontSize).toBe("");

    renderProvider();
    expect(control.level).toBe(3);
    expect(document.documentElement.style.fontSize).toBe("137.5%");
  });

  it("ignores a broken saved value", () => {
    writeScoped(FONT_SIZE_STORAGE_KEY, "big");
    renderProvider();
    expect(control.level).toBe(0);
  });
});
