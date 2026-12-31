import { reactive } from "vue"
import { apiFetch } from "../api/http"
import {
  normalizeAvatarBackgroundFit,
  normalizeAvatarBackgroundId,
} from "../types/avatarBackground"
import { normalizeReplyLanguage } from "../types/lockedLanguage"
import { normalizeReplyMode } from "../types/replyMode"
import { normalizeVoiceMode } from "../types/voiceMode"
import {
  STORAGE_KEYS,
  currentPrefScope,
  hasPref,
  readPref,
  setPrefScope,
  writePref,
  writeProjectPref,
} from "../utils/storageUtils"

function normalizeCameraPreviewScale(value: string): number {
  const scale = Number.parseFloat(value)
  if (!Number.isFinite(scale)) return 1
  return Math.min(1.35, Math.max(0.85, scale))
}

/** The account's own mouth engine; "" follows what an admin set for the character. */
export function normalizeMouthEngine(value: string): "" | "original" | "v2" {
  return value === "original" || value === "v2" ? value : ""
}

function loadState() {
  return {
    ttsProvider: readPref(STORAGE_KEYS.TTS_ENGINE, "auto"),
    characterId: readPref(STORAGE_KEYS.CHARACTER_ID, ""),
    projectId: readPref(STORAGE_KEYS.PROJECT_ID, "default"),
    personaId: readPref(STORAGE_KEYS.PERSONA_ID, "default"),
    voiceMode: normalizeVoiceMode(readPref(STORAGE_KEYS.VOICE_MODE, "text")),
    ttsVoice: readPref(STORAGE_KEYS.TTS_VOICE, ""),
    backgroundId: normalizeAvatarBackgroundId(readPref(STORAGE_KEYS.BACKGROUND_ID, "dark")),
    backgroundUrl: readPref(STORAGE_KEYS.BACKGROUND_URL, ""),
    backgroundFit: normalizeAvatarBackgroundFit(readPref(STORAGE_KEYS.BACKGROUND_FIT, "cover")),
    cameraPreviewScale: normalizeCameraPreviewScale(readPref(STORAGE_KEYS.CAMERA_PREVIEW_SCALE, "1")),
    replyMode: normalizeReplyMode(readPref(STORAGE_KEYS.REPLY_MODE, "fast")),
    lockedLanguage: normalizeReplyLanguage(readPref(STORAGE_KEYS.LOCKED_LANGUAGE, "")),
    mouthEngine: normalizeMouthEngine(readPref(STORAGE_KEYS.MOUTH_ENGINE, "")),
  }
}

export type SettingsState = ReturnType<typeof loadState>

const PREF_KEYS: Record<keyof SettingsState, string> = {
  ttsProvider: STORAGE_KEYS.TTS_ENGINE,
  characterId: STORAGE_KEYS.CHARACTER_ID,
  projectId: STORAGE_KEYS.PROJECT_ID,
  personaId: STORAGE_KEYS.PERSONA_ID,
  voiceMode: STORAGE_KEYS.VOICE_MODE,
  ttsVoice: STORAGE_KEYS.TTS_VOICE,
  backgroundId: STORAGE_KEYS.BACKGROUND_ID,
  backgroundUrl: STORAGE_KEYS.BACKGROUND_URL,
  backgroundFit: STORAGE_KEYS.BACKGROUND_FIT,
  cameraPreviewScale: STORAGE_KEYS.CAMERA_PREVIEW_SCALE,
  replyMode: STORAGE_KEYS.REPLY_MODE,
  lockedLanguage: STORAGE_KEYS.LOCKED_LANGUAGE,
  mouthEngine: STORAGE_KEYS.MOUTH_ENGINE,
}

/*
 * state 是這次實際在用的值，saved 是使用者親手存過的值，兩者刻意分開。
 *
 * 開場載入清單時會暫時清空、清單失敗或選擇失效時會退回帳號預設——這些都只是
 * 「這一次先用這個」，不是使用者的決定。以前用 watch 把 state 的每次變動都寫回
 * localStorage，清單載入失敗一次、或載入到一半就重整，存的選擇就被蓋成空字串或
 * 預設值，使用者的感受是下拉選單每次打開都回到預設。所以只有 saveSettings()
 * （使用者按套用）才寫入；開場挑選一律以 saved 為準，下次開啟會再試一次。
 */
const initial = loadState()
const state = reactive({ ...initial })
let saved: SettingsState = initial

/**
 * Rebind preferences to an account and reload them.
 *
 * store 是模組層級單例，在登入完成前就初始化了，所以帳號 id 到手時要重讀一次。
 * 先用這台瀏覽器存的值立刻開場，再向後端拿帳號存的設定（換電腦也在）；
 * 開場挑專案、聲音之前要等 settingsReady()，不然會先用到舊的。
 */
export function bindSettingsToAccount(accountId: string): void {
  if (currentPrefScope() === (accountId || "")) return
  setPrefScope(accountId)
  saved = loadState()
  Object.assign(state, saved)
  remoteLoad = accountId ? pullAccountSettings(accountId) : Promise.resolve()
}

const PREFERENCES_PATH = "/api/v1/settings/my-preferences"
// 後端慢或掛掉時最多等這麼久就用瀏覽器存的值開場，不能讓整個前台卡住。
const REMOTE_WAIT_MS = 3000
let remoteLoad: Promise<void> = Promise.resolve()

/** Resolves once the account's saved settings are in (or given up on). */
export function settingsReady(): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined
  const giveUp = new Promise<void>((resolve) => { timer = setTimeout(resolve, REMOTE_WAIT_MS) })
  return Promise.race([remoteLoad, giveUp]).finally(() => clearTimeout(timer))
}

async function pullAccountSettings(accountId: string): Promise<void> {
  let values: Record<string, string>
  try {
    const res = await apiFetch(PREFERENCES_PATH)
    if (!res.ok) return
    values = ((await res.json()) as { values?: Record<string, string> }).values ?? {}
  } catch {
    return
  }
  // 等回應期間換了帳號，這份就不是現在這個人的。
  if (currentPrefScope() !== accountId) return
  const fields = (Object.keys(values) as (keyof SettingsState)[]).filter((f) => f in PREF_KEYS)
  if (fields.length === 0) {
    // 帳號還沒存過：把這台瀏覽器以前存的帶上去，換台電腦才接得到。
    const local = (Object.keys(PREF_KEYS) as (keyof SettingsState)[]).filter((f) => hasPref(PREF_KEYS[f]))
    if (local.length) void pushAccountSettings(Object.fromEntries(local.map((f) => [f, saved[f]])))
    return
  }
  // 寫進瀏覽器當快取再重讀，正規化（範圍、預設值）與本機讀取走同一條路。
  for (const field of fields) writePref(PREF_KEYS[field], values[field])
  saved = loadState()
  Object.assign(state, saved)
}

let unsent: { scope: string; values: Record<string, string> } | null = null
let sending = false

/**
 * Send the latest settings, one request at a time.
 *
 * 按一次套用會連續存好幾個欄位（引擎、聲音…）。各送各的話，先送的可能後到，舊聲音就
 * 蓋掉新的，引擎與聲音配不起來。所以同時改的併成一筆，前一筆回來才送下一筆。
 */
async function pushAccountSettings(patch: Partial<SettingsState>): Promise<void> {
  const scope = currentPrefScope()
  if (!scope) return
  const values = Object.fromEntries(
    Object.entries(patch).map(([field, value]) => [field, String(value)]),
  )
  unsent = { scope, values: { ...(unsent?.scope === scope ? unsent.values : {}), ...values } }
  if (sending) return
  sending = true
  try {
    await Promise.resolve()
    while (unsent) {
      const next: { scope: string; values: Record<string, string> } = unsent
      unsent = null
      // 等待期間換了帳號，這份就不能存到現在這個人身上。
      if (next.scope !== currentPrefScope()) continue
      try {
        await apiFetch(PREFERENCES_PATH, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ values: next.values }),
        })
      } catch {
        // 存不到後端就只留在這台；下次按套用會再送一次。
      }
    }
  } finally {
    sending = false
  }
}

/** Apply settings the user chose and remember them for next time. */
export function saveSettings(patch: Partial<SettingsState>): void {
  Object.assign(state, patch)
  saved = { ...saved, ...patch }
  const currentProjectId = patch.projectId ?? state.projectId
  for (const field of Object.keys(patch) as (keyof SettingsState)[]) {
    const key = PREF_KEYS[field]
    const val = String(patch[field])
    writePref(key, val)
    if (
      currentProjectId &&
      (field === "characterId" || field === "backgroundId")
    ) {
      writeProjectPref(currentProjectId, key, val)
    }
  }
  void pushAccountSettings(patch)
}

/** What the user last saved; bootstrap prefers these over account defaults. */
export function savedSettings(): Readonly<SettingsState> {
  return saved
}

export function useSettingsStore() {
  return state
}
