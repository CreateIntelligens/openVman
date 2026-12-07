import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

import { readScoped, writeScoped } from "../utils/scopedStorage";

/**
 * 後台整體字級（VH-447）：五段，第 1 段是原本大小。調的是根元素（html）的字級，
 * 後台的字與間距都用 rem，所以整頁一起等比放大，各頁不用個別處理。
 * 選擇存在這個瀏覽器、依帳號分開（跟深淺色同一套 scopedStorage）。
 */
export const FONT_SCALES = [1, 1.125, 1.25, 1.375, 1.5] as const;
export const FONT_SIZE_STORAGE_KEY = "admin-font-size";

function readLevel(): number {
  const saved = Number(readScoped(FONT_SIZE_STORAGE_KEY));
  return Number.isInteger(saved) && saved >= 0 && saved < FONT_SCALES.length ? saved : 0;
}

interface FontSizeContextType {
  /** 0 起算；0 是原本大小。 */
  level: number;
  setLevel: (level: number) => void;
}

const FontSizeContext = createContext<FontSizeContextType | undefined>(undefined);

export function FontSizeProvider({ children }: { children: ReactNode }) {
  const [level, setLevelState] = useState(readLevel);

  useEffect(() => {
    const root = window.document.documentElement;
    root.style.fontSize = level === 0 ? "" : `${FONT_SCALES[level] * 100}%`;
    writeScoped(FONT_SIZE_STORAGE_KEY, String(level));
  }, [level]);

  // 登出後回到登入頁時恢復原本大小：登入頁不屬於任何帳號的設定。
  useEffect(() => () => {
    window.document.documentElement.style.fontSize = "";
  }, []);

  const setLevel = (next: number) => {
    setLevelState(Math.min(FONT_SCALES.length - 1, Math.max(0, Math.round(next))));
  };

  return (
    <FontSizeContext.Provider value={{ level, setLevel }}>
      {children}
    </FontSizeContext.Provider>
  );
}

export function useFontSize() {
  const context = useContext(FontSizeContext);
  if (context === undefined) {
    throw new Error("useFontSize must be used within a FontSizeProvider");
  }
  return context;
}
