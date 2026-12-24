/**
 * 觸控按久一點也算按到。
 *
 * 有些觸控機台（實測 FarBar 的 WebView）與 Android 瀏覽器在長按後不送 `click`，慢慢按的人會覺得按鈕沒反應。
 * 這裡掛在 document 上，所有按鈕都有效：手指在同一顆按鈕上放開後，等一下還沒有 `click` 就代為觸發一次。
 */
const MOVE_TOLERANCE_PX = 16
/** 正常的 click 緊跟在 pointerup 之後；等這麼久還沒來就當作瀏覽器不會送。 */
const NATIVE_CLICK_WAIT_MS = 80
/** 代按之後，同一次觸控的原生 click 才晚到：這段時間內的那一下不算。 */
const LATE_CLICK_MS = 700

interface Touch {
  id: number
  button: HTMLElement
}

function buttonAt(target: EventTarget | null): HTMLElement | null {
  return target instanceof Element ? target.closest<HTMLElement>("button") : null
}

/** 這個原生 click 是不是那次觸控產生的；鍵盤、滑鼠與別次觸控都不是。 */
function belongsTo(event: MouseEvent, touch: Touch): boolean {
  if (event.detail === 0 || buttonAt(event.target) !== touch.button) return false
  // 舊版 Safari 的 click 沒有 pointerId，只能認按鈕。
  const { pointerId } = event as Partial<PointerEvent>
  return pointerId === undefined || pointerId === touch.id
}

export function installLongPressClick(root: Document = document): () => void {
  let press: (Touch & { x: number; y: number }) | null = null
  let waiting: (Touch & { timer: ReturnType<typeof setTimeout> }) | null = null
  let replaced: (Touch & { at: number }) | null = null

  function pressWaiting(): void {
    if (!waiting) return
    const { id, button, timer } = waiting
    clearTimeout(timer)
    waiting = null
    if (!button.isConnected) return
    replaced = { id, button, at: performance.now() }
    button.click()
  }

  function onDown(event: PointerEvent): void {
    // 下一次按下開始時上一次的 click 還沒來，就不會來了。
    pressWaiting()
    const button = buttonAt(event.target)
    // 又按同一顆就是新的一下，不能再擋；按別顆時留著，上一顆晚到的 click 仍要擋。
    if (replaced?.button === button) replaced = null
    press = null
    if (event.pointerType !== "touch" || !event.isPrimary) return
    if (button) press = { id: event.pointerId, button, x: event.clientX, y: event.clientY }
  }

  function onUp(event: PointerEvent): void {
    const started = press
    press = null
    if (!started || started.id !== event.pointerId) return
    if (Math.hypot(event.clientX - started.x, event.clientY - started.y) > MOVE_TOLERANCE_PX) return
    // 觸控的 target 一直是按下的那顆；要看放開的位置上是不是還是它（可能已經換頁或被蓋住）。
    if (buttonAt(root.elementFromPoint(event.clientX, event.clientY)) !== started.button) return
    waiting = { id: started.id, button: started.button, timer: setTimeout(pressWaiting, NATIVE_CLICK_WAIT_MS) }
  }

  function onCancel(): void {
    press = null
  }

  function onClick(event: MouseEvent): void {
    if (!event.isTrusted) return
    if (waiting && belongsTo(event, waiting)) {
      clearTimeout(waiting.timer)
      waiting = null
      return
    }
    if (replaced && belongsTo(event, replaced) && performance.now() - replaced.at < LATE_CLICK_MS) {
      replaced = null
      event.preventDefault()
      event.stopImmediatePropagation()
    }
  }

  root.addEventListener("pointerdown", onDown, true)
  root.addEventListener("pointerup", onUp, true)
  root.addEventListener("pointercancel", onCancel, true)
  root.addEventListener("click", onClick, true)
  return () => {
    if (waiting) clearTimeout(waiting.timer)
    root.removeEventListener("pointerdown", onDown, true)
    root.removeEventListener("pointerup", onUp, true)
    root.removeEventListener("pointercancel", onCancel, true)
    root.removeEventListener("click", onClick, true)
  }
}
