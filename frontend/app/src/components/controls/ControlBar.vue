<template>
  <div ref="barRef" class="control-bar" :class="{ 'control-bar--menu-open': menuOpen }" @keydown.esc="closeMenu(true)">
    <div class="control-bar__left">
      <div class="control-bar__title">
        <!-- 訪客模式下長按標題叫出解鎖，給現場人員用，所以不做成按鈕外觀。 -->
        <h2
          @pointerdown="startHold"
          @pointerup="cancelHold"
          @pointerleave="cancelHold"
          @pointercancel="cancelHold"
          @contextmenu.prevent
        >{{ title || "openVman" }}</h2>
        <!-- 展示模式的記號：來賓看來只是小圖示，現場人員知道這台鎖著、按住標題可以解鎖。 -->
        <span
          v-if="locked"
          class="kiosk-lock"
          role="img"
          aria-label="展示模式：按住標題 3 秒解鎖"
          title="展示模式：按住標題 3 秒解鎖"
        >
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <rect x="4" y="11" width="16" height="10" rx="2"/>
            <path d="M8 11V7a4 4 0 0 1 8 0v4"/>
          </svg>
        </span>
        <span class="status-pill" :class="`status-pill--${status.tone}`" role="status">
          <span class="status-pill__dot" aria-hidden="true" />
          {{ status.label }}
        </span>
      </div>
      <!-- 訪客模式不給來賓看到帳號、也不讓他按到登出；長按標題輸入密碼後會跟設定一起出現。 -->
      <SessionLabel v-if="settingsVisible !== false" />
    </div>

    <!-- 手機只留一顆三點，其他按鈕收進下拉選單；較寬的畫面照樣攤開，這兩顆不出現。 -->
    <button
      v-if="immersive"
      type="button"
      class="control-btn control-phone"
      aria-label="結束全螢幕"
      @click="$emit('toggleImmersive')"
    >
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M8 3v3a2 2 0 0 1-2 2H3M21 8h-3a2 2 0 0 1-2-2V3M3 16h3a2 2 0 0 1 2 2v3M16 21v-3a2 2 0 0 1 2-2h3"/>
      </svg>
    </button>
    <button
      ref="menuButtonRef"
      type="button"
      class="control-btn control-phone"
      aria-label="更多功能"
      aria-controls="control-menu"
      :aria-expanded="menuOpen"
      @click="menuOpen = !menuOpen"
    >
      <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
        <circle cx="12" cy="5" r="1.75"/><circle cx="12" cy="12" r="1.75"/><circle cx="12" cy="19" r="1.75"/>
      </svg>
    </button>

    <div id="control-menu" class="control-bar__right" @click="handleMenuClick">
      <SessionLabel v-if="settingsVisible !== false" class="control-menu__account" />
      <button
        v-if="cameraAvailable"
        class="control-btn"
        :class="{ 'control-btn--active': cameraActive }"
        :disabled="disabled"
        @click="$emit('toggleCamera')"
        :title="cameraTitle"
        :aria-label="cameraTitle"
      >
        <svg v-if="cameraActive" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M16 10v4a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V8a1 1 0 0 1 1-1h2"/>
          <path d="m23 7-7 5 7 5z"/>
          <line x1="2" y1="2" x2="22" y2="22"/>
        </svg>
        <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="m23 7-7 5 7 5z"/>
          <rect x="1" y="5" width="15" height="14" rx="2" ry="2"/>
        </svg>
        <span class="control-button__label">
          {{ cameraActive ? '關鏡頭' : '開鏡頭' }}
        </span>
      </button>

      <label
        v-if="cameraActive && immersive"
        class="camera-size-control"
        title="鏡頭大小"
      >
        <span>鏡頭大小</span>
        <input
          type="range"
          min="0.85"
          max="1.35"
          step="0.05"
          :value="cameraPreviewScale ?? 1"
          aria-label="調整鏡頭大小"
          @input="handleCameraPreviewScaleInput"
        />
      </label>

      <button
        v-if="settingsVisible !== false"
        class="control-btn settings-btn"
        :disabled="settingsDisabled"
        aria-label="系統設定"
        title="系統設定"
        @click="$emit('openSettings')"
      >
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="3"/>
          <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>
        </svg>
        <span class="control-button__label">設定</span>
      </button>

      <button
        class="control-btn"
        :class="{ 'control-btn--active': immersive }"
        @click="$emit('toggleImmersive')"
        :title="immersive ? '結束全螢幕' : '全螢幕'"
        :aria-label="immersive ? '結束全螢幕' : '全螢幕'"
      >
        <svg v-if="!immersive" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M8 3H5a2 2 0 0 0-2 2v3"/>
          <path d="M21 8V5a2 2 0 0 0-2-2h-3"/>
          <path d="M3 16v3a2 2 0 0 0 2 2h3"/>
          <path d="M16 21h3a2 2 0 0 0 2-2v-3"/>
        </svg>
        <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M8 3v3a2 2 0 0 1-2 2H3"/>
          <path d="M21 8h-3a2 2 0 0 1-2-2V3"/>
          <path d="M3 16h3a2 2 0 0 1 2 2v3"/>
          <path d="M16 21v-3a2 2 0 0 1 2-2h3"/>
        </svg>
        <span class="control-button__label">
          {{ immersive ? '結束全螢幕' : '全螢幕' }}
        </span>
      </button>

      <!-- 一般模式才有：看得到這顆就知道不是展示模式，按了先說明怎麼回來再確認。 -->
      <button
        v-if="kioskSwitchable"
        class="control-btn"
        :class="{ 'control-btn--active': confirmingKiosk }"
        type="button"
        :aria-expanded="confirmingKiosk"
        @click="confirmingKiosk = !confirmingKiosk"
      >
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <rect x="4" y="11" width="16" height="10" rx="2"/>
          <path d="M8 11V7a4 4 0 0 1 8 0v4"/>
        </svg>
        <span class="control-button__label">展示模式</span>
      </button>

      <button
        v-if="settingsVisible !== false"
        class="control-btn control-btn--logout"
        type="button"
        :disabled="loggingOut"
        @click="handleLogout"
      >
        {{ loggingOut ? "登出中…" : "登出" }}
      </button>
    </div>

    <div v-if="kioskSwitchable && confirmingKiosk" class="kiosk-confirm" role="group" aria-label="切換成展示模式">
      <p>
        展示模式會藏起設定與登出，給來賓使用。要回來：按住畫面上的標題 3 秒（開始畫面在正中間，對話畫面在左上角），輸入這個帳號的密碼。
      </p>
      <div class="kiosk-confirm__actions">
        <button type="button" class="control-btn control-btn--active" @click="confirmEnterKiosk">確定切換</button>
        <button type="button" class="control-btn" @click="confirmingKiosk = false">先不要</button>
      </div>
    </div>

    <p v-if="errorMessage" class="error-banner">{{ errorMessage }}</p>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import { useSessionLogout } from "../../composables/useSessionLogout";
import { createHold } from "../../composables/holdToUnlock";
import SessionLabel from "../auth/SessionLabel.vue";

import type { AvatarState } from "../../composables/useAvatarChat";

export interface PersonaSummary {
  persona_id: string
  label: string
}

const props = defineProps<{
  state: AvatarState
  disabled?: boolean
  errorMessage?: string | null
  cameraActive?: boolean
  /** 視覺服務可用時才顯示鏡頭按鈕；未啟用就整個不出現。 */
  cameraAvailable?: boolean
  settingsDisabled?: boolean
  /** 訪客模式藏起設定；沒傳就照舊顯示。 */
  settingsVisible?: boolean
  /** 角色或專案名稱，給訪客看的，不是產品名。 */
  title?: string
  listening?: boolean
  immersive?: boolean
  cameraPreviewScale?: number
  /** 一般模式且能切換時顯示「展示模式」鈕（帳號固定或壓測時不給）。 */
  kioskSwitchable?: boolean
  /** 展示模式鎖著時在標題旁顯示鎖頭。 */
  locked?: boolean
}>()

const { loggingOut, handleLogout } = useSessionLogout();

const emit = defineEmits<{
  openSettings: []
  unlockRequest: []
  toggleCamera: []
  toggleImmersive: []
  cameraPreviewScaleChange: [scale: number]
  enterKiosk: []
}>()

const barRef = ref<HTMLElement>()
const menuButtonRef = ref<HTMLButtonElement>()
const menuOpen = ref(false)

function closeMenu(restoreFocus = false): void {
  if (!menuOpen.value) return
  menuOpen.value = false
  if (restoreFocus) menuButtonRef.value?.focus()
}

// 選了一項就收起來，焦點交回三點鈕（被收掉的按鈕不能留著焦點）；調鏡頭大小的滑桿要能一直拖，不收。
function handleMenuClick(event: MouseEvent): void {
  if ((event.target as Element).closest("button")) closeMenu(true)
}

function handleOutsidePointer(event: PointerEvent): void {
  if (!barRef.value?.contains(event.target as Node)) closeMenu()
}

onMounted(() => document.addEventListener("pointerdown", handleOutsidePointer))
onUnmounted(() => document.removeEventListener("pointerdown", handleOutsidePointer))

const confirmingKiosk = ref(false)
watch(() => props.kioskSwitchable, (switchable) => {
  if (!switchable) confirmingKiosk.value = false
})

function confirmEnterKiosk(): void {
  confirmingKiosk.value = false
  emit("enterKiosk")
}

const hold = createHold(() => emit("unlockRequest"))
const cancelHold = hold.cancel

// 長按而不是連點：來賓隨手點幾下不會誤觸，現場人員知道要按住。
function startHold(): void {
  if (props.settingsVisible !== false) return
  hold.start()
}

onUnmounted(cancelHold)

const status = computed(() => {
  if (props.state === "CONNECTING" || props.state === "RECONNECTING") return { label: "連線中", tone: "busy" }
  if (props.state === "ERROR") return { label: "暫停服務", tone: "error" }
  if (props.state === "THINKING") return { label: "思考中", tone: "busy" }
  if (props.state === "SPEAKING") return { label: "說話中", tone: "active" }
  if (props.listening) return { label: "聆聽中", tone: "active" }
  // 還沒開始對話時是 DISCONNECTED（第一句才連線），對來賓來說就是在等他開口。
  return { label: "在線", tone: "idle" }
})

const cameraTitle = computed(() =>
  props.cameraActive ? "關閉攝影機" : "開啟攝影機"
)

function handleCameraPreviewScaleInput(event: Event): void {
  const target = event.target as HTMLInputElement | null
  if (!target) return
  emit("cameraPreviewScaleChange", Number(target.value))
}
</script>

<style scoped>
.control-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.75rem 1rem;
  border-radius: 0.75rem;
  border: 1px solid var(--line);
  background: var(--bg-soft);
  box-shadow: 0 1px 3px rgba(28, 26, 23, 0.06);
  padding: 1rem 1.25rem;
}

/* 基準寬度留給標題：放不下時整條換行，而不是把標題擠到看不見（它也是長按解鎖的位置）。 */
.control-bar__left {
  flex: 1 1 10rem;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.15rem;
}

.control-bar__title {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  min-width: 0;
}

/* 長按標題叫出解鎖：不要選字或跳出系統選單，那會取消按住。 */
.control-bar__title h2 {
  user-select: none;
  -webkit-user-select: none;
  -webkit-touch-callout: none;
}

.kiosk-lock {
  display: inline-flex;
  flex-shrink: 0;
  color: var(--text-soft);
}

.kiosk-confirm {
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem 1rem;
  border-radius: 0.5rem;
  padding: 0.6rem 0.875rem;
  background: var(--bg);
  border: 1px solid var(--line);
  color: var(--text);
  font-size: 0.85rem;
}
.kiosk-confirm p {
  flex: 1 1 18rem;
  margin: 0;
}
.kiosk-confirm__actions {
  display: flex;
  gap: 0.5rem;
}

.status-pill {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  flex-shrink: 0;
  padding: 0.2rem 0.65rem;
  border-radius: 999rem;
  border: var(--hairline) solid var(--line);
  background: var(--bg);
  color: var(--text-soft);
  font-size: 0.8rem;
  font-weight: 500;
}
.status-pill__dot {
  width: 0.5rem;
  height: 0.5rem;
  border-radius: 50%;
  background: currentColor;
}
.status-pill--idle { color: rgb(var(--ov-color-success)); }
.status-pill--active { color: var(--primary); }
.status-pill--busy { color: var(--text-soft); }
.status-pill--busy .status-pill__dot { animation: status-pulse 1.2s ease-in-out infinite; }
.status-pill--error { color: rgb(var(--ov-color-danger)); }

@keyframes status-pulse {
  50% { opacity: 0.3; }
}

@media (prefers-reduced-motion: reduce) {
  .status-pill--busy .status-pill__dot { animation: none; }
}

.control-bar h2 {
  margin: 0;
  color: var(--text);
  font-family: var(--ov-font-display);
  font-size: 1.15rem;
  font-weight: 700;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.control-bar__right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 0.75rem;
  min-width: 0;
}

.control-btn {
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
  padding: 0.4rem 0.85rem;
  border: 1px solid var(--line);
  border-radius: 0.5rem;
  background: var(--bg);
  color: var(--text-soft);
  font-size: 0.85rem;
  font-weight: 500;
  cursor: pointer;
  transition: background 0.15s, color 0.15s, border-color 0.15s;
  white-space: nowrap;
  min-height: 2.75rem;
}
.control-btn:hover:not(:disabled) {
  background: var(--bg-soft);
  border-color: var(--primary);
  color: var(--primary);
}
.control-btn--active {
  background: var(--primary);
  border-color: var(--primary);
  color: #fff;
}
.control-btn--active:hover:not(:disabled) {
  background: var(--primary-hover);
  border-color: var(--primary-hover);
  color: #fff;
}
.control-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.camera-size-control {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  min-width: 9rem;
  padding: 0.35rem 0.7rem;
  border: var(--hairline) solid var(--line);
  border-radius: 0.5rem;
  background: rgba(255, 255, 255, 0.45);
  color: var(--text-soft);
  font-size: 0.8rem;
  font-weight: 500;
  white-space: nowrap;
}

.camera-size-control input {
  width: 6rem;
  accent-color: var(--primary);
}

.error-banner {
  width: 100%;
  margin: 0;
  border-radius: 0.5rem;
  padding: 0.6rem 0.875rem;
  background: color-mix(in srgb, rgb(var(--ov-color-danger)) 7%, var(--bg-soft));
  border: 1px solid color-mix(in srgb, rgb(var(--ov-color-danger)) 18%, var(--line));
  color: rgb(var(--ov-color-danger));
  font-size: 0.85rem;
  font-weight: 500;
}

/* 橫放時高度最缺：工具列壓成一行，把高度留給對話和輸入框。 */
@media (max-height: 30rem) and (min-width: 30.0625rem) {
  .control-bar {
    gap: 0.5rem;
    padding: 0.5rem 0.75rem;
  }

  .control-bar__left {
    flex-basis: 6rem;
  }

  .control-bar__right {
    gap: 0.4rem;
  }

  .control-btn {
    padding-inline: 0.5rem;
  }
}

.control-phone,
.control-menu__account {
  display: none;
}

/* 手機：上面只留一行（標題＋三點），其餘收進選單，高度留給虛擬人與對話。 */
@media (max-width: 30rem) {
  .control-bar {
    position: relative;
    flex-wrap: wrap;
    gap: 0.25rem;
    padding: 0.375rem 0.375rem 0.375rem 0.875rem;
  }

  .control-bar__left {
    flex: 1 1 0;
    min-width: 0;
  }

  .control-bar__left > :not(.control-bar__title) {
    display: none;
  }

  .control-phone {
    display: inline-flex;
    flex: none;
    justify-content: center;
    width: 2.75rem;
    padding: 0;
    border-color: transparent;
    background: transparent;
  }

  .control-bar__right {
    position: absolute;
    top: calc(100% + 0.375rem);
    right: 0;
    z-index: 30;
    display: none;
    flex-direction: column;
    align-items: stretch;
    gap: 0.125rem;
    min-width: 13rem;
    padding: 0.375rem;
    border: var(--hairline) solid var(--line);
    border-radius: 0.75rem;
    background: var(--bg-soft);
    box-shadow: 0 0.5rem 1.5rem rgb(var(--ov-color-content) / 0.18);
  }

  .control-bar--menu-open .control-bar__right {
    display: flex;
  }

  .control-bar__right .control-btn {
    justify-content: flex-start;
    gap: 0.75rem;
    min-height: 2.75rem;
    padding-inline: 0.75rem;
    border-color: transparent;
    background: transparent;
    font-size: 0.95rem;
  }

  .control-menu__account {
    display: block;
    padding: 0.375rem 0.75rem;
  }

  .error-banner,
  .kiosk-confirm {
    flex-basis: 100%;
    margin: 0.25rem 0.5rem 0.375rem 0;
  }
}
</style>
