<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import CustomSelect from './CustomSelect.vue'
import {
  type BackgroundOption,
  buildAsrProviderOptions,
  buildBackgroundOptions,
  buildCharacterOptions,
  buildTtsProviderOptions,
  buildTtsVoiceOptions,
  isSelectedOptionOffline,
  OFFLINE_ENGINE_NOTICE,
  parseOpenVmanCharacterValue,
  toOpenVmanCharacterValue,
} from '../../utils/settingsOptions'
import { LANGUAGE_ROUTE_LABELS } from "../../composables/useLanguageRoutes";
import type { AvatarState } from "../../composables/useAvatarChat";
import type { TtsProvider } from "../../composables/useTtsStreamer";
import { TAIWANESE_REPLY } from "../../types/lockedLanguage";
import { REPLY_MODES, type ReplyMode } from "../../types/replyMode";
import { LIVE_VOICE_MODE_AVAILABLE } from "../../types/voiceMode";
import {
  isUploadedAvatarBackgroundId,
  type AvatarBackgroundFit,
  type AvatarBackgroundId,
  type BuiltInAvatarBackgroundId,
} from "../../types/avatarBackground";

interface Character {
  id: string
  name: string
  in_project_scope?: boolean
  /** 這個帳號可以自己改用的嘴型引擎；沒有就是不能選。 */
  mouth_engine_choices?: string[]
}

export interface PersonaSummary {
  persona_id: string
  label: string
}

export interface ProjectSummary {
  project_id: string
  label: string
  document_count?: number
  persona_count?: number
}

export interface AvatarBackgroundSummary {
  background_id: string
  label: string
  url: string
  in_project_scope?: boolean
}

const props = defineProps<{
  /** 展示機台狀態：off 可開啟、device 這台開著可關、account 帳號固定。 */
  kioskSource?: 'off' | 'device' | 'account'

  open: boolean
  characters: Character[]
  currentCharId: string | null
  /** 自己選的嘴型引擎；空字串是照人物設定。 */
  mouthEngine: string
  ttsProvider: string
  ttsVoice: string
  ttsProviders: TtsProvider[]
  /** 這個帳號被授權的語音辨識引擎；空陣列代表不能自選。 */
  asrEngines: { id: string; label: string; in_project_scope?: boolean }[]
  asrOffline?: string[]
  asrProvider: string
  projects: ProjectSummary[]
  currentProjectId: string
  personas: PersonaSummary[]
  currentPersonaId: string
  personasLoading?: boolean
  voiceMode?: 'live' | 'text'
  replyMode: ReplyMode
  /** 設定裡選的回答語言；空字串是跟著提問的語言。 */
  lockedLanguage?: string
  /** 網址 ?lang= 指定的語言；有的話優先於上面的設定，這裡不能改。 */
  urlLockedLanguage?: string
  backgroundId: AvatarBackgroundId
  backgroundUrl: string
  backgroundFit: AvatarBackgroundFit
  backgrounds: AvatarBackgroundSummary[]
  state: AvatarState
  disabled?: boolean
  /** 後台在知識庫設定開的語言分流；只有中文時不顯示開關。 */
  languageRoutesAvailable?: string[]
  /** 目前開著的分流（後台開的，扣掉前台臨時關掉的）。 */
  languageRoutesActive?: string[]
}>()

const emit = defineEmits<{
  'update:open': [boolean]
  languageRoutesChange: [routes: string[]]
  charChange: [charId: string]
  mouthEngineChange: [engine: string]
  ttsProviderChange: [provider: string]
  asrProviderChange: [provider: string]
  ttsVoiceChange: [voice: string]
  projectChange: [projectId: string]
  personaChange: [personaId: string]
  voiceModeChange: [mode: 'live' | 'text']
  replyModeChange: [mode: ReplyMode]
  lockedLanguageChange: [language: string]
  backgroundChange: [
    backgroundId: AvatarBackgroundId,
    backgroundUrl: string,
    backgroundFit: AvatarBackgroundFit,
  ]
  apply: []
}>()

const builtInBackgroundOptions: { id: BuiltInAvatarBackgroundId; label: string; url: string }[] = [
  { id: 'dark', label: '深色', url: '' },
  { id: 'clinic', label: '診間', url: '' },
  { id: 'studio', label: '棚拍', url: '' },
  { id: 'custom', label: '自訂', url: '' },
]

const backgroundFitOptions: { id: AvatarBackgroundFit; label: string; description: string }[] = [
  { id: 'cover', label: '填滿', description: '裁切邊緣' },
  { id: 'contain', label: '完整顯示', description: '保留整張' },
  { id: 'repeat', label: '平鋪', description: '重複小圖' },
]

const backgroundOptions = computed<BackgroundOption[]>(() =>
  buildBackgroundOptions(builtInBackgroundOptions, props.backgrounds)
)

type DraftFields = {
  projectId: string
  personaId: string
  charId: string
  mouthEngine: string
  ttsProvider: string
  ttsVoice: string
  asrProvider: string
  voiceMode: 'live' | 'text'
  replyMode: ReplyMode
  lockedLanguage: string
  spokenLanguages: string[]
  backgroundId: AvatarBackgroundId
  backgroundUrl: string
  backgroundFit: AvatarBackgroundFit
}

/*
 * 這次開啟裡使用者動過的欄位；沒動過的一律跟著目前的設定（props）走。
 *
 * 以前在打開那一刻把 props 拍成草稿：清單還在載入時打開，草稿就停在空字串或
 * 預設值，清單回來也不會更新，按主按鈕就把它們當成使用者的選擇存下去。只記
 * 「改了什麼」就沒有這個問題：晚到的值照樣顯示，套用只送出使用者真的改的。
 */
const edits = reactive<Partial<DraftFields>>({})

function draftField<K extends keyof DraftFields>(key: K, current: () => DraftFields[K]) {
  return computed<DraftFields[K]>({
    get: () => (key in edits ? (edits[key] as DraftFields[K]) : current()),
    set: (value) => {
      edits[key] = value
    },
  })
}

function forget(...keys: (keyof DraftFields)[]): void {
  for (const key of keys) delete edits[key]
}

const draftProjectId = draftField('projectId', () => props.currentProjectId)
const draftCharId = draftField('charId', () => props.currentCharId ?? '')
const draftMouthEngine = draftField('mouthEngine', () => props.mouthEngine)
const draftTtsProvider = draftField('ttsProvider', () => props.ttsProvider)
const draftAsrProvider = draftField('asrProvider', () => props.asrProvider)
const draftTtsVoice = draftField('ttsVoice', () => props.ttsVoice)
const draftVoiceMode = draftField('voiceMode', () => props.voiceMode ?? 'text')
const draftReplyMode = draftField('replyMode', () => props.replyMode)
const draftLockedLanguage = draftField('lockedLanguage', () => props.lockedLanguage ?? '')
const draftSpokenLanguages = draftField('spokenLanguages', () => props.languageRoutesActive ?? [])
const draftBackgroundId = draftField('backgroundId', () => props.backgroundId)
const draftBackgroundUrl = draftField('backgroundUrl', () => props.backgroundUrl)
const draftBackgroundFit = draftField('backgroundFit', () => props.backgroundFit)
// 換了專案就跟著新專案的清單挑（有同名的就留著，否則預設）；沒換就是目前的人設。
const draftPersonaId = draftField('personaId', () =>
  draftProjectId.value === props.currentProjectId
    ? props.currentPersonaId
    : pickPersonaId(props.currentPersonaId),
)
const dialogRef = ref<HTMLDialogElement | null>(null)
let previouslyFocused: HTMLElement | null = null

const draftCharacterValue = computed({
  get: () => toOpenVmanCharacterValue(draftCharId.value),
  set: (value: string) => {
    draftCharId.value = parseOpenVmanCharacterValue(value)
  },
})

function pickPersonaId(preferred: string): string {
  if (props.personas.some((p) => p.persona_id === preferred)) return preferred
  return props.personas.find((p) => p.persona_id === 'default')?.persona_id
    ?? props.personas[0]?.persona_id
    ?? 'default'
}

watch(() => props.open, async (open) => {
  if (open) {
    forget(...(Object.keys(edits) as (keyof DraftFields)[]))
    previouslyFocused = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null
    await nextTick()
    dialogRef.value?.showModal()
    dialogRef.value
      ?.querySelector<HTMLElement>('select, input, button:not(.modal-close)')
      ?.focus()
    return
  }
  dialogRef.value?.close()
  await nextTick()
  previouslyFocused?.focus()
  previouslyFocused = null
})

/** 使用者換了語音引擎：聲音改成那個引擎的預設；換回原本的引擎就回到原本的聲音。 */
function handleTtsProviderDraftChange(id: string): void {
  if (id === props.ttsProvider) {
    forget('ttsProvider', 'ttsVoice')
    return
  }
  draftTtsVoice.value = props.ttsProviders.find((x) => x.id === id)?.default_voice ?? ''
}

const activeTtsProvider = computed(() =>
  props.ttsProviders.find(p => p.id === draftTtsProvider.value)
)
// 只有一個引擎的人沒得選，不要多出一個看不懂的欄位；但存著的引擎已不在清單裡時要能換過去。
const showEnginePicker = computed(() =>
  props.ttsProviders.some((provider) => provider.id !== props.ttsProvider)
)

const projectOptions = computed(() =>
  props.projects.map((p) => ({ value: p.project_id, label: p.label || p.project_id }))
)

const projectLanguages = computed(() => props.languageRoutesAvailable ?? [])
const languageLabel = (code: string) => LANGUAGE_ROUTE_LABELS[code] ?? code
/** 夾在中文句子裡的英文、西文名稱前後空一格。 */
const inSentence = (code: string) => (/^\p{Script=Latin}/u.test(languageLabel(code)) ? ` ${languageLabel(code)} ` : languageLabel(code))

/** 至少留一種；只剩一種時那一格不能再取消。 */
function isOnlySpokenLanguage(route: string): boolean {
  return draftSpokenLanguages.value.length === 1 && draftSpokenLanguages.value[0] === route
}

// 知識庫沒開的語言不列；已經存著的留著，才看得到、也改得掉。
const answerLanguages = computed(() => {
  const saved = props.lockedLanguage
  return saved && !projectLanguages.value.includes(saved) ? [...projectLanguages.value, saved] : projectLanguages.value
})
const lockedLanguageOptions = computed(() =>
  props.urlLockedLanguage
    ? [{ value: draftLockedLanguage.value, label: languageLabel(props.urlLockedLanguage) }]
    : [{ value: '', label: '跟著提問的語言' }, ...answerLanguages.value.map((code) => ({ value: code, label: languageLabel(code) }))]
)
const lockedLanguageHint = computed(() => {
  if (props.urlLockedLanguage) return '這個網址已經指定回答語言，這裡不能改。'
  const code = draftLockedLanguage.value
  if (!code) return ''
  if (!projectLanguages.value.includes(code)) {
    return code === TAIWANESE_REPLY
      ? '這個知識庫沒有開台語，目前不會用台語回答。'
      : `這個知識庫沒有開${inSentence(code)}，可能查不到資料。`
  }
  return code === TAIWANESE_REPLY
    ? '每一句都用台語念，畫面上的文字仍是中文。'
    : `不管用什麼語言問，都用${inSentence(code)}回答，也只查${inSentence(code)}的資料。`
})
// 只有一種語言的知識庫沒得選就不顯示；看存著的設定而不是草稿，改回「跟著提問的語言」時欄位才不會先消失。
const showAnswerLanguage = computed(() =>
  projectLanguages.value.length > 1 || Boolean(props.lockedLanguage) || Boolean(props.urlLockedLanguage)
)

const personaOptions = computed(() =>
  props.personas.map((p) => ({
    value: p.persona_id,
    label: p.label === 'default' ? '預設' : p.label,
  }))
)

const characterOptions = computed(() =>
  buildCharacterOptions(props.characters)
)

const mouthEngineChoices = computed(() =>
  props.characters.find((character) => character.id === draftCharId.value)?.mouth_engine_choices
)
// 沒有 v2 素材的人物不列 v2；已經選著的留著，才看得到、也改得掉。
const mouthEngineOptions = computed(() => [
  { value: '', label: '照人物設定' },
  { value: 'original', label: '原版' },
  { value: 'v2', label: 'v2' },
].filter(({ value }) =>
  value === '' || value === draftMouthEngine.value || mouthEngineChoices.value?.includes(value)))
// 選擇跟著帳號、不跟著人物：換到沒有 v2 素材的人物時要說清楚看到的是什麼。
const mouthEngineHint = computed(() =>
  draftMouthEngine.value === 'v2' && !mouthEngineChoices.value?.includes('v2')
    ? '這個人物沒有 v2 素材，會照人物設定顯示。' : ''
)

const ttsProviderOptions = computed(() => buildTtsProviderOptions(props.ttsProviders))
const selectedTtsOffline = computed(() =>
  isSelectedOptionOffline(ttsProviderOptions.value, draftTtsProvider.value)
)

// 不再有「預設（依系統設定）」選項：後台的全站預設拔掉了（2026-09-24），沒選過的人
// 直接顯示實際在用的引擎。在用的那個沒授權給這個帳號時也列出來，選單才不會空白。
const asrProviderOptions = computed(() =>
  buildAsrProviderOptions(props.asrEngines, props.asrProvider, props.asrOffline)
)
const selectedAsrOffline = computed(() =>
  isSelectedOptionOffline(asrProviderOptions.value, draftAsrProvider.value)
)

// 「自動」與沒有聲音可挑的引擎也留著這一格：換引擎時欄位忽然消失，會以為壞掉。
const ttsVoiceOptions = computed(() => {
  const options = buildTtsVoiceOptions(activeTtsProvider.value)
  return options.length ? options : [{ value: draftTtsVoice.value, label: '由系統挑選' }]
})
const projectDisabled = computed(() => Boolean(props.disabled) || props.projects.length === 0)
const personaDisabled = computed(() =>
  Boolean(props.disabled) || Boolean(props.personasLoading) || !draftProjectId.value
)

const needsReconnect = computed(() =>
  draftProjectId.value !== props.currentProjectId ||
  draftPersonaId.value !== props.currentPersonaId ||
  draftCharId.value !== (props.currentCharId ?? '') ||
  draftMouthEngine.value !== props.mouthEngine ||
  draftTtsProvider.value !== props.ttsProvider ||
  draftAsrProvider.value !== props.asrProvider ||
  draftTtsVoice.value !== props.ttsVoice ||
  draftVoiceMode.value !== (props.voiceMode ?? 'text') ||
  draftLockedLanguage.value !== (props.lockedLanguage ?? '') ||
  draftReplyMode.value !== props.replyMode
)
const isBackgroundDirty = computed(() =>
  draftBackgroundId.value !== props.backgroundId ||
  resolvedDraftBackgroundUrl.value !== props.backgroundUrl.trim() ||
  draftBackgroundFit.value !== props.backgroundFit
)
const isSpokenLanguagesDirty = computed(() => {
  const current = props.languageRoutesActive ?? []
  return draftSpokenLanguages.value.length !== current.length
    || draftSpokenLanguages.value.some((route) => !current.includes(route))
})
const isDirty = computed(() =>
  needsReconnect.value || isBackgroundDirty.value || isSpokenLanguagesDirty.value
)
const applyDisabled = computed(() =>
  Boolean(props.personasLoading) || Boolean(props.disabled)
)
const applyLabel = computed(() => {
  if (!isDirty.value) return '關閉'
  return needsReconnect.value ? '套用並重新連線' : '套用'
})
const resolvedDraftBackgroundUrl = computed(() => {
  if (draftBackgroundId.value === 'custom') return draftBackgroundUrl.value.trim()
  const option = backgroundOptions.value.find((item) => item.id === draftBackgroundId.value)
  if (option) return option.url
  // 上傳的背景清單還沒載入（或載入失敗）：沒換背景就沿用目前的網址，不要當成空的。
  return draftBackgroundId.value === props.backgroundId ? props.backgroundUrl.trim() : ''
})

function backgroundSwatchClass(option: BackgroundOption): string {
  if (isUploadedAvatarBackgroundId(option.id)) return 'background-option__swatch--uploaded'
  return `background-option__swatch--${option.id}`
}

function backgroundSwatchStyle(option: BackgroundOption): Record<string, string> {
  if (!option.swatchUrl) return {}
  return { backgroundImage: `url(${JSON.stringify(option.swatchUrl)})` }
}

function handleProjectDraftChange(): void {
  // 人物、聲音、ASR、背景的清單都依專案而定。以前換專案只當草稿、只預覽人設，
  // 其他選單停在舊專案，要關掉重開才會換。改成選了就套用，依專案而定的欄位
  // 放掉草稿，跟著新專案的清單與預設走。
  const projectId = draftProjectId.value
  if (projectId !== props.currentProjectId) emit('projectChange', projectId)
  forget(
    'projectId', 'personaId', 'charId',
    'ttsProvider', 'ttsVoice', 'asrProvider', 'spokenLanguages', 'lockedLanguage',
    'backgroundId', 'backgroundUrl', 'backgroundFit',
  )
}

function applyAndClose(): void {
  if (draftProjectId.value !== props.currentProjectId) {
    emit('projectChange', draftProjectId.value)
  }
  if (draftPersonaId.value !== props.currentPersonaId) {
    emit('personaChange', draftPersonaId.value)
  }
  // 要在換人物之前送：新人物載入時才讀得到這次選的引擎。
  if (draftMouthEngine.value !== props.mouthEngine) {
    emit('mouthEngineChange', draftMouthEngine.value)
  }
  if (draftCharId.value !== (props.currentCharId ?? '')) {
    emit('charChange', draftCharId.value)
  }
  if (draftAsrProvider.value !== props.asrProvider) {
    emit('asrProviderChange', draftAsrProvider.value)
  }
  if (draftTtsProvider.value !== props.ttsProvider) {
    emit('ttsProviderChange', draftTtsProvider.value)
  }
  if (draftTtsVoice.value !== props.ttsVoice) {
    emit('ttsVoiceChange', draftTtsVoice.value)
  }
  if (draftVoiceMode.value !== (props.voiceMode ?? 'text')) {
    emit('voiceModeChange', draftVoiceMode.value)
  }
  if (draftReplyMode.value !== props.replyMode) {
    emit('replyModeChange', draftReplyMode.value)
  }
  if (draftLockedLanguage.value !== (props.lockedLanguage ?? '')) {
    emit('lockedLanguageChange', draftLockedLanguage.value)
  }
  if (isSpokenLanguagesDirty.value) {
    emit('languageRoutesChange', draftSpokenLanguages.value)
  }
  if (isBackgroundDirty.value) {
    emit(
      'backgroundChange',
      draftBackgroundId.value,
      resolvedDraftBackgroundUrl.value,
      draftBackgroundFit.value,
    )
  }
  if (needsReconnect.value) emit('apply')
  emit('update:open', false)
}

function close(): void {
  emit('update:open', false)
}

function handleDialogClick(event: MouseEvent): void {
  if (event.target === event.currentTarget) close()
}
</script>

<template>
  <Teleport to="body">
    <Transition name="modal">
      <dialog
        v-if="open"
        ref="dialogRef"
        class="modal-card"
        aria-label="設定"
        @cancel.prevent="close"
        @click="handleDialogClick"
      >
          <div class="modal-header">
            <h3>設定</h3>
            <button
              type="button"
              class="modal-close"
              aria-label="關閉設定"
              @click="close"
            >
              ✕
            </button>
          </div>

          <div class="modal-body">
            <!-- 知識庫與人設是一組：換了知識庫就要重挑人設，放同一列才看得
                 出關聯，也不必為了兩個下拉各佔掉一整行。 -->
            <div class="field-row">
              <div class="field-card">
                <span class="field-card__label">知識庫</span>
                <CustomSelect
                  v-model="draftProjectId"
                  aria-label="知識庫"
                  :options="projectOptions"
                  :disabled="projectDisabled"
                  @change="handleProjectDraftChange"
                />
              </div>

              <div class="field-card">
                <span class="field-card__label">個性</span>
                <CustomSelect
                  v-model="draftPersonaId"
                  aria-label="個性"
                  :options="personaOptions"
                  :disabled="personaDisabled"
                />
              </div>
            </div>

            <div v-if="showAnswerLanguage" class="field-card field-card--full">
              <span class="field-card__label">用哪種語言回答</span>
              <CustomSelect
                v-model="draftLockedLanguage"
                aria-label="用哪種語言回答"
                :options="lockedLanguageOptions"
                :disabled="disabled || Boolean(urlLockedLanguage)"
              />
              <small v-if="lockedLanguageHint" class="field-card__hint">
                {{ lockedLanguageHint }}
              </small>
            </div>

            <!-- 聲音的清單由引擎決定，所以緊接在引擎後面；名稱長（例如「Hayley · 青年女聲 02（臺灣台語）」），
                 有引擎可選時獨佔一列才放得下。 -->
            <div class="field-row">
              <div class="field-card">
                <span class="field-card__label">人物</span>
                <CustomSelect
                  v-model="draftCharacterValue"
                  aria-label="人物"
                  :options="characterOptions"
                />
              </div>

              <div v-if="mouthEngineChoices" class="field-card">
                <span class="field-card__label">嘴型</span>
                <CustomSelect
                  v-model="draftMouthEngine"
                  aria-label="嘴型"
                  :options="mouthEngineOptions"
                  :disabled="disabled"
                />
                <small v-if="mouthEngineHint" class="field-card__hint">{{ mouthEngineHint }}</small>
              </div>

              <div v-if="showEnginePicker" class="field-card" :class="{ 'field-card--full': mouthEngineChoices }">
                <span class="field-card__label">語音引擎</span>
                <CustomSelect
                  v-model="draftTtsProvider"
                  aria-label="語音引擎"
                  :options="ttsProviderOptions"
                  :disabled="disabled"
                  @change="handleTtsProviderDraftChange"
                />
              </div>

              <div v-if="ttsProviders.length" class="field-card" :class="{ 'field-card--full': showEnginePicker || mouthEngineChoices }">
                <span class="field-card__label">聲音</span>
                <CustomSelect
                  v-model="draftTtsVoice"
                  aria-label="聲音"
                  :options="ttsVoiceOptions"
                  :disabled="disabled"
                />
              </div>

              <small v-if="selectedTtsOffline" class="field-card__hint field-card__hint--warn field-card--full">
                {{ OFFLINE_ENGINE_NOTICE }}
              </small>
            </div>

            <div class="field-card field-card--full">
              <span class="field-card__label">背景</span>
              <div class="background-options">
                <label
                  v-for="option in backgroundOptions"
                  :key="option.id"
                  class="background-option"
                  :class="{
                    'background-option--active': draftBackgroundId === option.id,
                    'background-option--out-of-scope': option.in_project_scope === false,
                  }"
                >
                  <input
                    type="radio"
                    v-model="draftBackgroundId"
                    :value="option.id"
                    :disabled="disabled"
                  />
                  <span
                    class="background-option__swatch"
                    :class="backgroundSwatchClass(option)"
                    :style="backgroundSwatchStyle(option)"
                  />
                  <span class="background-option__content">
                    <span class="background-option__label">{{ option.label }}</span>
                    <small
                      v-if="option.in_project_scope === false"
                      class="background-option__scope-note"
                    >
                      不在專案範圍內，一般使用者無法使用
                    </small>
                  </span>
                </label>
              </div>
              <input
                v-if="draftBackgroundId === 'custom'"
                v-model="draftBackgroundUrl"
                class="background-url-input"
                type="url"
                :disabled="disabled"
                placeholder="https://..."
              />
              <span class="field-card__sublabel">顯示方式</span>
              <div class="background-fit-options">
                <label
                  v-for="option in backgroundFitOptions"
                  :key="option.id"
                  class="background-fit-option"
                  :class="{ 'background-fit-option--active': draftBackgroundFit === option.id }"
                >
                  <input
                    type="radio"
                    v-model="draftBackgroundFit"
                    :value="option.id"
                    :disabled="disabled"
                  />
                  <span class="background-fit-option__text">
                    <strong>{{ option.label }}</strong>
                    <small>{{ option.description }}</small>
                  </span>
                </label>
              </div>
            </div>

            <!-- 一般人只需要上面那幾項；辨識引擎這些工作人員才看得懂，收起來。 -->
            <details class="settings-advanced">
              <summary>進階設定</summary>
              <div class="settings-advanced__body">
                <!-- 聽哪些語言是語音辨識的事，跟引擎放一起；放在「用哪種語言回答」旁邊會分不清。
                     沒有被授權任何引擎就不列引擎：只有「預設」的選單看起來像壞掉。 -->
                <div v-if="asrEngines.length || projectLanguages.length > 1" class="field-card field-card--full">
                  <span class="field-card__label">語音辨識</span>
                  <template v-if="asrEngines.length">
                    <CustomSelect
                      v-model="draftAsrProvider"
                      aria-label="語音辨識"
                      :options="asrProviderOptions"
                      :disabled="disabled"
                    />
                    <small v-if="selectedAsrOffline" class="field-card__hint field-card__hint--warn">
                      {{ OFFLINE_ENGINE_NOTICE }}
                    </small>
                  </template>
                  <fieldset v-if="projectLanguages.length > 1" class="language-group" :disabled="disabled">
                    <legend class="field-card__sublabel">麥克風要聽哪些語言</legend>
                    <div class="language-options">
                      <label
                        v-for="route in projectLanguages"
                        :key="route"
                        class="language-option"
                        :class="{ 'language-option--active': draftSpokenLanguages.includes(route) }"
                      >
                        <input
                          v-model="draftSpokenLanguages"
                          type="checkbox"
                          :value="route"
                          :disabled="isOnlySpokenLanguage(route)"
                        />
                        {{ languageLabel(route) }}
                      </label>
                    </div>
                    <small class="field-card__hint">可以選好幾種，至少留一種。只勾會用到的，比較不會聽錯。</small>
                  </fieldset>
                </div>

            <div v-if="LIVE_VOICE_MODE_AVAILABLE" class="field-card field-card--full">
              <span class="field-card__label">對話模式</span>
              <div class="mode-toggle">
                <label class="mode-option" :class="{ 'mode-option--active': draftVoiceMode === 'live' }">
                  <input type="radio" v-model="draftVoiceMode" value="live" :disabled="disabled" />
                  <svg
                    class="mode-option__icon"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.75"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <rect x="9" y="2" width="6" height="12" rx="3" />
                    <path d="M5 10a7 7 0 0 0 14 0M12 17v5M8 22h8" />
                  </svg>
                  <span class="mode-option__text">
                    <strong>即時</strong>
                    <small>Gemini Live 即時語音</small>
                  </span>
                </label>
                <label class="mode-option" :class="{ 'mode-option--active': draftVoiceMode === 'text' }">
                  <input type="radio" v-model="draftVoiceMode" value="text" :disabled="disabled" />
                  <svg
                    class="mode-option__icon"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.75"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M21 15a4 4 0 0 1-4 4H8l-5 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4Z" />
                    <path d="M8 10h.01M12 10h.01M16 10h.01" />
                  </svg>
                  <span class="mode-option__text">
                    <strong>標準</strong>
                    <small>文字 AI（多模型）</small>
                  </span>
                </label>
              </div>
            </div>

            <div class="field-card field-card--full">
              <span class="field-card__label">回答方式</span>
              <div class="mode-toggle">
                <label
                  v-for="option in REPLY_MODES"
                  :key="option.value"
                  class="mode-option"
                  :class="{ 'mode-option--active': draftReplyMode === option.value }"
                >
                  <input
                    type="radio"
                    v-model="draftReplyMode"
                    :value="option.value"
                    :disabled="disabled"
                  />
                  <span class="mode-option__text">
                    <strong>{{ option.label }}</strong>
                    <small>{{ option.hint }}</small>
                  </span>
                </label>
              </div>
            </div>
            <!-- 切換成展示模式改在控制列的「展示模式」鈕；帳號固定的關不掉，這裡只說明。 -->
            <p v-if="kioskSource === 'account'" class="kiosk-note">
              這個帳號固定是展示機台。現場人員按住畫面上的標題 3 秒、輸入密碼，可以暫時叫出設定。
            </p>
              </div>
            </details>
          </div>

          <div class="modal-footer">
            <button v-if="isDirty" type="button" class="btn-cancel" @click="close">取消</button>
            <button
              type="button"
              class="btn-apply"
              :class="{ 'btn-apply--dirty': isDirty }"
              :disabled="applyDisabled"
              @click="applyAndClose"
            >
              {{ applyLabel }}
            </button>
          </div>
      </dialog>
    </Transition>
  </Teleport>
</template>

<style scoped>
@import "../../styles/settings-modal.css";
</style>
