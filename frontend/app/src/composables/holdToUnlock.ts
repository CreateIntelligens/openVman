import { UNLOCK_HOLD_MS } from "./useVisitorMode";

/**
 * 按住 UNLOCK_HOLD_MS 才觸發的手勢，給現場人員叫出解鎖用。
 *
 * 來賓隨手點不會誤觸；按住期間手指移開或系統取消（捲動、長按選字）就作廢。
 * `consumeFired()` 讓外層的 click 知道這次是長按，不要再當成一般點擊。
 */
export function createHold(onHold: () => void, ms: number = UNLOCK_HOLD_MS) {
  let timer: ReturnType<typeof setTimeout> | null = null;
  let fired = false;

  function cancel(): void {
    if (timer !== null) clearTimeout(timer);
    timer = null;
  }

  function start(): void {
    cancel();
    fired = false;
    timer = setTimeout(() => {
      timer = null;
      fired = true;
      onHold();
    }, ms);
  }

  function consumeFired(): boolean {
    const was = fired;
    fired = false;
    return was;
  }

  return { start, cancel, consumeFired };
}
