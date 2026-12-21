<script setup lang="ts">
import { onUnmounted } from "vue"
import { createHold } from "../composables/holdToUnlock"

defineProps<{
  title: string
  /** 能收音才提示「直接說話」，不然只說可以打字。 */
  canSpeak: boolean
  /** 給現場人員的解鎖說明，空字串就不顯示（壓測帳號按住也解不開）。 */
  unlockHint: string
}>()

const emit = defineEmits<{
  (e: "start"): void
  (e: "unlockRequest"): void
}>()

// 展示機台一開始就是這個全螢幕畫面，蓋住了控制列的標題；現場人員要能直接在
// 這裡按住標題叫出解鎖，不必先替來賓開始一段對話。
const hold = createHold(() => emit("unlockRequest"))
onUnmounted(hold.cancel)

function handleClick(): void {
  // 長按放開時瀏覽器還會送一次 click，那次不能變成「開始對話」。
  if (hold.consumeFired()) return
  emit("start")
}
</script>

<template>
  <button type="button" class="start-overlay" autofocus @click="handleClick">
    <span class="start-overlay__card">
      <span
        class="start-overlay__title"
        @pointerdown="hold.start"
        @pointerup="hold.cancel"
        @pointerleave="hold.cancel"
        @pointercancel="hold.cancel"
        @contextmenu.prevent
      >{{ title || "歡迎" }}<svg
          class="start-overlay__lock"
          width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
          role="img" aria-label="展示模式：按住標題 3 秒解鎖"
        ><title>展示模式：按住標題 3 秒解鎖</title><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg></span>
      <span class="start-overlay__cta">點一下開始對話</span>
      <span class="start-overlay__hint">
        {{ canSpeak ? "點完就可以直接說話，也可以打字問我" : "點完就可以打字問我" }}
      </span>
      <span v-if="unlockHint" class="start-overlay__unlock-hint">{{ unlockHint }}</span>
    </span>
  </button>
</template>

<style scoped>
.start-overlay {
  position: fixed;
  inset: 0;
  z-index: var(--ov-z-modal);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 1.5rem;
  border: 0;
  background: color-mix(in srgb, var(--bg) 55%, transparent);
  backdrop-filter: blur(0.375rem);
  color: var(--text);
  font: inherit;
  cursor: pointer;
}

.start-overlay__card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 0.75rem;
  max-width: 32rem;
  width: 100%;
  padding: 2.5rem 2rem;
  border-radius: 1.25rem;
  border: var(--hairline) solid var(--line);
  background: var(--bg-soft);
  box-shadow: 0 1rem 3rem rgba(28, 26, 23, 0.18);
  text-align: center;
}

.start-overlay__lock {
  margin-inline-start: 0.4em;
  vertical-align: 0.1em;
  color: var(--text-soft);
}

.start-overlay__title {
  font-family: var(--ov-font-display);
  font-size: clamp(1.5rem, 4vw, 2.25rem);
  font-weight: 700;
  /* 長按時不要選字或跳出系統選單，那會取消按住。 */
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none;
}

.start-overlay__cta {
  margin-top: 0.5rem;
  padding: 0.9rem 2.25rem;
  border-radius: 999rem;
  background: var(--primary);
  color: #fff;
  font-size: clamp(1.1rem, 2.6vw, 1.4rem);
  font-weight: 700;
  animation: start-breathe 2.4s ease-in-out infinite;
}

.start-overlay__hint {
  color: var(--text-soft);
  font-size: 0.95rem;
}

.start-overlay__unlock-hint {
  margin-top: 0.5rem;
  color: var(--text-soft);
  font-size: 0.8rem;
  opacity: 0.85;
}

.start-overlay:focus-visible .start-overlay__cta {
  outline: 0.1875rem solid var(--primary);
  outline-offset: 0.25rem;
}

@keyframes start-breathe {
  50% { transform: scale(1.04); }
}

@media (prefers-reduced-motion: reduce) {
  .start-overlay__cta { animation: none; }
}
</style>
