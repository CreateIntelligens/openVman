<template>
  <section
    class="chat-panel"
    :class="{ 'chat-panel--compact': compact, 'chat-panel--qa-open': quickQaOpen && !compact }"
  >
    <ChatMessageList
      :messages="messages"
      :is-thinking="isThinking"
      :is-typing="isTyping"
      :compact="compact"
      :show-sources="showSources"
    />

    <!-- 快速問題（VH-455）：平板以上在對話區、輸入框上方展開，蓋掉訊息列表；
         手機與全螢幕由 QuickQaPanel 自己移到外層顯示。 -->
    <slot name="quick-qa" />

    <!-- 還沒開口前，給來賓幾個能問的題目；問過一題後就收起來，想看更多用快速問題。 -->
    <div
      v-if="!compact && messages.length === 0 && suggestions.length"
      class="suggestion-row"
      role="group"
      aria-label="推薦問題"
    >
      <p class="suggestion-title">可以這樣問：</p>
      <button
        v-for="item in suggestions"
        :key="item.message"
        type="button"
        class="suggestion-chip"
        :disabled="!canSend"
        @click="emit('suggest', item.message, item.sourcePath, item.label)"
      >
        {{ item.label }}
      </button>
    </div>

    <div class="chat-input-bar" :data-action="phoneAction" @mousedown="keepFocusOnPress" @click="releaseFocusOnPress">
      <AsrButton
        :is-listening="asrListening"
        :is-paused="asrPaused"
        :is-transcribing="asrTranscribing"
        :disabled="!canSend || !asrSupported"
        :is-supported="asrSupported"
        :label="asrButtonLabel"
        @toggle="emit('asr-toggle')"
      />
      <button
        type="button"
        class="quick-qa-btn"
        :class="{ 'quick-qa-btn--active': quickQaOpen }"
        :aria-expanded="quickQaOpen"
        aria-controls="quick-qa-panel"
        aria-label="快速問題"
        title="快速問題"
        @click="emit('quick-qa-toggle')"
      >
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="12" cy="12" r="9"/>
          <path d="M9.4 9.3a2.7 2.7 0 0 1 5.2.9c0 1.8-2.6 2.3-2.6 3.8"/>
          <line x1="12" y1="17" x2="12.01" y2="17"/>
        </svg>
        <span class="quick-qa-btn__label">快速問題</span>
      </button>
      <!-- 給螢幕閱讀器的收音狀態；看得到的人讀的是輸入框裡的提示。 -->
      <span class="composer-status" role="status" aria-live="polite">{{ asrStatusText }}</span>
      <label class="composer-shell" :class="{ 'composer-shell--listening': asrStatusText }">
        <span class="composer-label">輸入問題</span>
        <MicLevel v-if="asrListening && !asrPaused" class="composer-mic-level" :level="micLevel" />
        <input
          ref="inputRef"
          v-model="inputText"
          type="text"
          :placeholder="composerPlaceholder"
          :disabled="!canSend"
          :aria-describedby="feedbackMessage ? 'chat-composer-feedback' : undefined"
          @input="feedbackMessage = ''"
          @keydown.enter="handleComposerEnter"
          @focus="handleComposerFocus"
          @blur="emit('composing', false)"
        />
      </label>
      <!-- 回覆中且沒打字時，送出鈕變成停止；打了字直接送出也會先停掉目前的回答。 -->
      <button
        v-if="responding && !inputText.trim()"
        class="chat-send-btn chat-stop-btn"
        aria-label="停止回答"
        @click="emit('stop')"
      >
        <svg class="chat-send-btn__icon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="1.5"/></svg>
        <span class="chat-send-btn__label">停止</span>
      </button>
      <button
        v-else
        class="chat-send-btn"
        :disabled="!canSend || !inputText.trim()"
        aria-label="送出"
        @click="handleSend"
      >
        <svg class="chat-send-btn__icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M6 11l6-6 6 6"/></svg>
        <span class="chat-send-btn__label">送出</span>
      </button>
      <p
        v-if="feedbackMessage"
        id="chat-composer-feedback"
        class="chat-input-feedback"
        role="alert"
      >
        {{ feedbackMessage }}
      </p>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from "vue";
import type { ChatMessage } from "../../composables/useAvatarChat";
import AsrButton from "./AsrButton.vue";
import ChatMessageList from "./ChatMessageList.vue";
import MicLevel from "./MicLevel.vue";
import type { SuggestedQuestion } from "../controls/quickQaText";

const props = withDefaults(defineProps<{
  messages: ChatMessage[]
  canSend?: boolean
  placeholder?: string
  isThinking?: boolean
  isTyping?: boolean
  asrListening?: boolean
  /** 語音對話開著，但虛擬人出聲中，麥克風暫時關閉。 */
  asrPaused?: boolean
  asrSupported?: boolean
  /** 伺服器引擎是整段上傳：停止收音到出字之間有幾秒空窗，要讓使用者看得到。 */
  asrTranscribing?: boolean
  /** 操作方式不同，提示也不同：continuous 講完自動送（瀏覽器辨識，或伺服器
   *  引擎 + VAD）；push-to-talk 要再按一次才送（VAD 起不來時的退路）。 */
  asrInputMode?: 'continuous' | 'push-to-talk'
  /** VAD 偵測到正在講話。瀏覽器辨識沒有這個訊號，一律是 false。 */
  asrSpeaking?: boolean
  /** VAD 還在載模型／要麥克風，這段期間說的話收不到。 */
  asrStarting?: boolean
  asrInterim?: string
  asrError?: string
  /** 虛擬人正在想或在講；送出鈕換成停止。 */
  responding?: boolean
  compact?: boolean
  /** 檔名和原文是給管理者查證用的；訪客看不懂，也不該看到。 */
  showSources?: boolean
  /** 收音時的即時音量（0～1），讓使用者知道麥克風有收到聲音。 */
  micLevel?: number
  suggestions?: SuggestedQuestion[]
  /** 快速問題展開中：按鈕顯示為按下，平板以上收起訊息列表讓位給題目。 */
  quickQaOpen?: boolean
}>(), {
  canSend: true,
  asrSupported: true,
  micLevel: 0,
  suggestions: () => [],
})

interface ComposerSendResult {
  accepted: boolean
  message?: string
}

const emit = defineEmits<{
  send: [text: string, done: (result: ComposerSendResult) => void]
  'asr-toggle': []
  stop: []
  suggest: [message: string, sourcePath?: string, label?: string]
  /** 輸入框聚焦中：手機上外層會縮小舞台，讓出位置給鍵盤。 */
  composing: [active: boolean]
  /** 輸入框左邊的「快速問題」被按下（VH-455）。 */
  'quick-qa-toggle': []
}>()

function handleComposerFocus(): void {
  emit("composing", true)
  // 舞台縮小加上鍵盤彈出要一點時間，等版面穩定再把輸入框捲進畫面。
  window.setTimeout(() => inputRef.value?.scrollIntoView({ block: "nearest" }), 320)
}

// 打字時手機版面不同。按下按鈕那一刻輸入框就失焦的話，版面先跳回去、按鈕從手指底下移走，這一下就沒按到；
// 所以按下時先留住焦點，按完才放掉（鍵盤跟著收起）。
function pressedButton(event: MouseEvent): boolean {
  return Boolean((event.target as Element).closest("button"))
}

function keepFocusOnPress(event: MouseEvent): void {
  if (pressedButton(event)) event.preventDefault()
}

function releaseFocusOnPress(event: MouseEvent): void {
  if (pressedButton(event)) inputRef.value?.blur()
}

const inputText = ref("")
const localFeedback = ref("")
const feedbackMessage = computed({
  get: () => props.asrError || localFeedback.value,
  set: (value: string) => {
    localFeedback.value = value
  },
})
// 收音狀態直接寫在輸入框裡：那是使用者按下麥克風後眼睛會看的地方。只靠按鈕
// 變色的話，使用者回報過「點了看不到反饋，不知道有沒有收音」。
const asrStatusText = computed(() => {
  if (props.asrPaused) return "虛擬人講完會繼續聽"
  // 載模型、要麥克風那一兩秒說的話收不到，照實講，不能假裝已經在聽。
  if (props.asrStarting) return "麥克風啟動中…"
  // 收音中上一句還在辨識時不叫人等：使用者可以接著講。
  if (!props.asrListening) return props.asrTranscribing ? "辨識中，請稍候…" : ""
  if (props.asrInterim) return `辨識中：${props.asrInterim}`
  if (props.asrInputMode === "push-to-talk") return "說完再按麥克風"
  return props.asrSpeaking ? "聽到了，說完會自動送出" : "請直接說話"
})
const asrButtonLabel = computed(() => {
  if (props.asrSupported === false) return "不支援語音"
  if (props.asrStarting) return "請稍候…"
  if (!props.asrListening) return props.asrTranscribing ? "辨識中…" : "按我說話"
  return props.asrInputMode === "push-to-talk" ? "說完按這裡" : "按這裡停止"
})
// 手機右下角只有一個位置：平常是麥克風，打了字換成送出，虛擬人在回答時換成打斷。
const phoneAction = computed(() => {
  // 要再按一次才會送的收音方式，收音中一定留著麥克風；打了字就換成送出的話，會沒有鈕可以結束收音。
  if (props.asrListening && props.asrInputMode === "push-to-talk") return "mic"
  if (inputText.value.trim()) return "send"
  if (props.responding) return "stop"
  return props.asrSupported === false ? "send" : "mic"
})
const composerPlaceholder = computed(() => props.asrInterim || asrStatusText.value || props.placeholder)
const inputRef = ref<HTMLInputElement>()

function handleComposerEnter(event: KeyboardEvent): void {
  // Safari 的組字確認可能已清掉 isComposing，仍會以 229 回報這次按鍵。
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  handleSend()
}

function handleSend(): void {
  const text = inputText.value.trim()
  if (!text || !props.canSend) return
  const draft = inputText.value
  localFeedback.value = ""
  emit("send", text, (result) => {
    if (result.accepted) {
      if (inputText.value === draft) inputText.value = ""
      return
    }
    localFeedback.value = result.message || "目前尚未連線，內容已保留，請稍後再試。"
  })
}
</script>

<style scoped>
.chat-panel {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: 100%;
  border-radius: 0.75rem;
  border: var(--hairline) solid var(--line);
  background: var(--bg-soft);
  box-shadow: var(--surface-shadow);
  overflow: hidden;
}

.chat-input-bar {
  flex-shrink: 0;
}

.suggestion-row {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  flex-shrink: 0;
  /* 左右對齊下面的輸入列。 */
  padding: 0 1.25rem 0.75rem;
}

.suggestion-chip {
  max-width: 100%;
  padding: 0.55rem 1rem;
  border: var(--hairline) solid color-mix(in srgb, var(--primary) 35%, var(--line));
  border-radius: 999rem;
  background: color-mix(in srgb, var(--primary) 6%, var(--bg));
  color: var(--text);
  font: inherit;
  font-size: 0.9rem;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
}
.suggestion-chip:hover:not(:disabled) {
  border-color: var(--primary);
  background: color-mix(in srgb, var(--primary) 12%, var(--bg));
}
.suggestion-chip:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.chat-input-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  min-width: 0;
  gap: 0.75rem;
  padding: 1rem 1.25rem;
  border-top: var(--hairline) solid var(--line);
  background: var(--bg-soft);
}

.chat-input-feedback {
  flex-basis: 100%;
  margin: 0;
  color: rgb(var(--ov-color-danger));
  font-size: 0.8rem;
}

.composer-shell {
  flex: 1 1 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  position: relative;
}

/* 疊在輸入框右側，收音時不讓版面跳動。 */
.composer-mic-level {
  position: absolute;
  top: 50%;
  right: 0.75rem;
  transform: translateY(-50%);
  pointer-events: none;
}

.suggestion-title {
  flex-basis: 100%;
  margin: 0;
  color: var(--text-soft);
  font-size: 0.85rem;
  font-weight: 600;
}

.composer-label {
  display: none;
}

/* 視覺上隱藏但螢幕閱讀器讀得到。display: none 會連輔助科技一起擋掉。 */
.composer-status {
  position: absolute;
  width: 0.0625rem;
  height: 0.0625rem;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}

/* 收音中的提示不能長得跟平常的 placeholder 一樣灰，否則等於沒提示。 */
.composer-shell--listening input {
  border-color: rgb(var(--ov-color-danger));
}

.composer-shell--listening input::placeholder {
  color: rgb(var(--ov-color-danger));
  opacity: 1;
}

.chat-input-bar input {
  height: 2.75rem;
  width: 100%;
  min-width: 0;
  border: var(--hairline) solid var(--line);
  border-radius: 0.5rem;
  background: var(--bg-soft);
  color: var(--text);
  font-size: 0.95rem;
  padding: 0 0.75rem;
  transition: border-color 0.15s, box-shadow 0.15s;
}

.chat-input-bar input:focus {
  border-color: var(--primary);
  box-shadow: 0 0 0 var(--focus-ring-size) color-mix(in srgb, var(--primary) 18%, transparent);
}

.chat-input-bar input:disabled {
  cursor: not-allowed;
  opacity: 0.6;
  background: var(--bg);
}

.chat-send-btn {
  flex: none;
  white-space: nowrap;
  min-height: 2.75rem;
  padding: 0 1.25rem;
  border: var(--hairline) solid var(--primary);
  border-radius: 0.5rem;
  background: var(--primary);
  color: rgb(var(--ov-color-content-inverse));
  font-size: 0.95rem;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color var(--ov-dur-micro) var(--ov-ease-out),
    transform var(--ov-dur-micro) var(--ov-ease-out);
}

.chat-send-btn__icon {
  display: none;
  width: 1.25rem;
  height: 1.25rem;
}

.quick-qa-btn {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.375rem;
  min-height: 2.75rem;
  min-width: 2.75rem;
  padding: 0 0.875rem;
  border: var(--hairline) solid var(--line);
  border-radius: 0.5rem;
  background: var(--bg);
  color: var(--primary);
  font-size: 0.95rem;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color var(--ov-dur-micro) var(--ov-ease-out),
    border-color var(--ov-dur-micro) var(--ov-ease-out),
    transform var(--ov-dur-micro) var(--ov-ease-out);
}

.quick-qa-btn svg {
  width: 1.25rem;
  height: 1.25rem;
}

.quick-qa-btn:active {
  transform: scale(0.96);
}

.quick-qa-btn--active {
  border-color: var(--primary);
  background: var(--primary);
  color: rgb(var(--ov-color-content-inverse));
}

@media (hover: hover) {
  .quick-qa-btn:not(.quick-qa-btn--active):hover {
    border-color: var(--primary);
  }
}

/* 平板以上：題目在對話區展開，訊息列表與推薦問題先讓位，收起就回來。
   手機與矮螢幕由 QuickQaPanel 移到外層全畫面顯示，這裡不收。 */
/* 正好是 QuickQaPanel「(max-width: 48rem), (max-height: 36rem)」的反面。改寫成「再大一點」的
   min-width，瀏覽器縮放出小數寬度時會落在兩邊都不算的縫裡。 */
@media (width > 48rem) and (height > 36rem) {
  .chat-panel--qa-open .chat-messages,
  .chat-panel--qa-open .suggestion-row {
    display: none;
  }
}

@media (hover: hover) {
  .chat-send-btn:hover:not(:disabled) {
    background: var(--primary-hover);
  }
}

.chat-stop-btn {
  background: var(--bg-soft);
  color: rgb(var(--ov-color-danger));
  border-color: rgb(var(--ov-color-danger));
}

@media (hover: hover) {
  .chat-stop-btn:hover:not(:disabled) {
    background: color-mix(in srgb, rgb(var(--ov-color-danger)) 10%, var(--bg-soft));
  }
}

.chat-send-btn:active:not(:disabled) {
  transform: translateY(0.0625rem);
}

.chat-send-btn:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}

.chat-panel--compact {
  height: auto;
  background: transparent;
  border: none;
  box-shadow: none;
}

.chat-panel--compact .chat-input-bar {
  /* 懸浮在影片上仍保留一整塊操作底色，避免把 disabled 或停止誤看成透明。 */
  gap: 0.5rem;
  border: var(--hairline) solid var(--line);
  border-radius: 0.75rem;
  padding: 0.5rem;
  background: var(--bg-soft);
}

.chat-panel--compact .chat-send-btn {
  padding-inline: 0.875rem;
}

/* 全螢幕的對話卡很窄，快速問題只留圖示。 */
.chat-panel--compact .quick-qa-btn {
  padding: 0;
}

.chat-panel--compact .quick-qa-btn__label {
  display: none;
}

/* 高度不夠時先收提示，輸入框優先留在畫面內。 */
@media (max-height: 36rem) {
  .suggestion-chip:nth-of-type(n + 2) {
    display: none;
  }
}

@media (max-height: 30rem) {
  .suggestion-row {
    display: none;
  }
}

/* 手機一排：左邊快速問題、中間輸入框、右邊一個位置（麥克風／送出／打斷，見 phoneAction）。 */
@media (max-width: 30rem) {
  .chat-input-bar,
  .chat-panel--compact .chat-input-bar {
    flex-wrap: wrap;
    gap: 0.5rem;
    padding: 0.625rem;
  }

  .quick-qa-btn,
  .asr-btn,
  .chat-send-btn,
  .chat-panel--compact .chat-send-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 2.75rem;
    height: 2.75rem;
    padding: 0;
    border-radius: 50%;
  }

  .asr-btn {
    order: 1;
  }

  .asr-btn:not(.asr-btn--active, .asr-btn--transcribing) {
    border-color: var(--primary);
    background: var(--primary);
    color: rgb(var(--ov-color-content-inverse));
  }

  .asr-btn :deep(.asr-btn__label),
  .chat-send-btn__label,
  .chat-input-bar:not([data-action="mic"]) .asr-btn,
  .chat-input-bar[data-action="mic"] .chat-send-btn {
    display: none;
  }

  .chat-send-btn__icon {
    display: block;
  }

  /* 小於 1rem 時 iOS Safari 一點輸入框就會放大整頁。 */
  .chat-input-bar input {
    border-radius: 1.375rem;
    padding-inline: 1rem;
    font-size: 1rem;
  }

  .chat-input-feedback {
    order: 2;
  }
}

@media (max-width: 48rem) {
  /* 手機的輸入列放不下文字，快速問題只留圖示（名稱在 aria-label）。 */
  .quick-qa-btn {
    padding: 0;
  }

  .quick-qa-btn__label {
    display: none;
  }
}

@media (max-width: 48rem) {
  /* 手機一題常佔一整行，四題會把輸入框擠出第一屏，只留兩題。 */
  .suggestion-chip:nth-of-type(n + 3) {
    display: none;
  }

  .chat-panel {
    flex: none;
    height: auto;
  }
}

/* 留位置給右側的音量條；放在最後，才不會被各尺寸的 input 內距蓋掉。 */
.chat-input-bar .composer-shell--listening input {
  padding-right: 2.75rem;
  text-overflow: ellipsis;
}
</style>
