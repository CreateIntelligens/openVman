import type { KeyboardEvent } from "react";

/**
 * 注音等輸入法選字中的按鍵屬於輸入法，不是要送出或選項目。
 * Safari 會在組字結束後才送出確認用的 Enter，那時 isComposing 已是 false，只剩 keyCode 229 認得出來。
 */
export function isImeComposing(event: KeyboardEvent): boolean {
  return event.nativeEvent.isComposing || event.keyCode === 229;
}
