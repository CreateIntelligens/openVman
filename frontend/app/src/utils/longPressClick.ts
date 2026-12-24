/**
 * 觸控按久一點也算按到。
 *
 * 有些觸控機台（實測 FarBar 的 WebView）與 Android 瀏覽器在長按後不送 `click`，慢慢按的人會覺得按鈕沒反應。
 * 這裡掛在 document 上，所有按鈕都有效：手指在同一顆按鈕上放開後，等一下還沒有 `click` 就代為觸發一次。
 */
const MOVE_TOLERANCE_PX = 16
/** 正常的 click 緊跟在 pointerup 之後；等這麼久還沒來就當作瀏覽器不會送。 */
const NATIVE_CLICK_WAIT_MS = 80
/** 代按之後原生 click 才晚到：這段時間內同一顆按鈕的那一下不算。 */
const LATE_CLICK_MS = 700

export function installLongPressClick(root: Document = document): () => void {
  let press: { id: number; button: HTMLElement; x: number; y: number } | null = null
  let timer: ReturnType<typeof setTimeout> | undefined
  let replaced: { button: HTMLElement; at: number } | null = null

  const buttonAt = (target: EventTarget | null): HTMLElement | null =>
    target instanceof Element ? target.closest<HTMLElement>("button") : null

  function onDown(event: PointerEvent): void {
    clearTimeout(timer)
    press = null
    if (event.pointerType !== "touch" || !event.isPrimary) return
    const button = buttonAt(event.target)
    if (button) press = { id: event.pointerId, button, x: event.clientX, y: event.clientY }
  }

  function onUp(event: PointerEvent): void {
    const started = press
    press = null
    if (!started || started.id !== event.pointerId) return
    if (Math.hypot(event.clientX - started.x, event.clientY - started.y) > MOVE_TOLERANCE_PX) return
    // 觸控的 target 一直是按下的那顆；要看放開的位置上是不是還是它（可能已經換頁或被蓋住）。
    if (buttonAt(root.elementFromPoint(event.clientX, event.clientY)) !== started.button) return
    timer = setTimeout(() => {
      if (!started.button.isConnected) return
      replaced = { button: started.button, at: performance.now() }
      started.button.click()
    }, NATIVE_CLICK_WAIT_MS)
  }

  function onCancel(): void {
    press = null
  }

  function onClick(event: MouseEvent): void {
    if (!event.isTrusted) return
    clearTimeout(timer)
    const late = replaced
    replaced = null
    if (late && buttonAt(event.target) === late.button && performance.now() - late.at < LATE_CLICK_MS) {
      event.preventDefault()
      event.stopImmediatePropagation()
    }
  }

  root.addEventListener("pointerdown", onDown, true)
  root.addEventListener("pointerup", onUp, true)
  root.addEventListener("pointercancel", onCancel, true)
  root.addEventListener("click", onClick, true)
  return () => {
    clearTimeout(timer)
    root.removeEventListener("pointerdown", onDown, true)
    root.removeEventListener("pointerup", onUp, true)
    root.removeEventListener("pointercancel", onCancel, true)
    root.removeEventListener("click", onClick, true)
  }
}
