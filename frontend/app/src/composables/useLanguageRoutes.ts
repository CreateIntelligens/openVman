/**
 * useLanguageRoutes — 麥克風聽哪幾種語言（設定「語音辨識」裡）。
 *
 * 後台在知識庫設定勾的分流是上限（GET /api/v1/language-routes）；前台只能在這個
 * 範圍內臨時關掉或勾回，存在這台瀏覽器、依專案分開。送 ASR／TTS／聊天時帶
 * 目前開著的分流，後端再跟後台設定取交集。至少要留一條。
 *
 * 台語分流開著時：ASR 由後端改用 Breeze、瀏覽器內建辨識停用（它聽不懂台語），
 * TTS 原本不是 VoxCPM／CosyVoice 就改用 VoxCPM。
 */
import { computed, ref, watch } from 'vue'

import { apiFetch, parseJson } from '../api/http'
import { STORAGE_KEYS, readPref, writePref } from '../utils/storageUtils'

export const LANGUAGE_ROUTE_LABELS: Record<string, string> = {
  zh: '中文',
  en: 'English',
  es: 'Español',
  nan: '台語',
  ja: '日本語',
  ko: '한국어',
}
export const TAIWANESE_ROUTE = 'nan'
// 第一個是台語自動切換的目標：CosyVoice 會把漢字轉成台文再唸。
const TAIWANESE_TTS_PROVIDERS = ['cosyvoice', 'voxcpm']

function readOffMap(): Record<string, string[]> {
  try {
    const parsed = JSON.parse(readPref(STORAGE_KEYS.LANGUAGE_ROUTES_OFF, '{}'))
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

export function useLanguageRoutes(projectId: () => string) {
  // 後台勾的分流，至少一條、不一定是中文。
  const available = ref<string[]>(['zh'])
  // available 是哪個專案的；換專案後、新清單回來前，手上的還是舊專案的。
  const loadedFor = ref<string | null>(null)
  const ready = computed(() => loadedFor.value === projectId())
  const offMap = ref<Record<string, string[]>>(readOffMap())

  let latestLoad = 0
  async function load(): Promise<void> {
    const project = projectId()
    const turn = ++latestLoad
    // 讀不到就當只有中文，不該因此不能講話。
    let languages = ['zh']
    try {
      const res = await apiFetch(
        `/api/v1/language-routes?project_id=${encodeURIComponent(project)}`,
      )
      const data = await parseJson<{ available?: string[] }>(res)
      if (data.available?.length) languages = data.available
    } catch {
      // 用上面的預設。
    }
    // 等回應的時候又換了專案（或換走又換回來）：只認最後一次，舊的不能蓋掉新的。
    if (turn !== latestLoad || project !== projectId()) return
    available.value = languages
    loadedFor.value = project
  }

  watch(projectId, () => void load(), { immediate: true })

  const off = computed(() => new Set(offMap.value[projectId()] ?? []))
  const active = computed(() => {
    const on = available.value.filter((route) => !off.value.has(route))
    // 至少留一條；舊資料或後台改了設定導致全關時，退回後台第一條。
    return on.length ? on : available.value.slice(0, 1)
  })
  const taiwaneseOn = computed(() => active.value.includes(TAIWANESE_ROUTE))
  const taiwaneseAvailable = computed(() => ready.value && available.value.includes(TAIWANESE_ROUTE))

  /** 一次換成這幾種；一種都沒有就不理（至少留一條），清單還是舊專案的也不寫。 */
  function setActive(routes: string[]): void {
    if (!ready.value) return
    const turnedOff = available.value.filter((route) => !routes.includes(route))
    if (turnedOff.length === available.value.length) return
    // 後台暫時沒開的語言不在這張清單上，之前關掉的紀錄要留著，重新開放時才不會又冒出來。
    const hidden = [...off.value].filter((route) => !available.value.includes(route))
    offMap.value = { ...offMap.value, [projectId()]: [...hidden, ...turnedOff] }
    writePref(STORAGE_KEYS.LANGUAGE_ROUTES_OFF, JSON.stringify(offMap.value))
  }

  /**
   * 合成這一句要帶的分流。用台語念跟聽不聽台語是兩回事：使用者沒勾自己會說台語，
   * 還是可以選台語回答，所以要念台語時補上台語這條，後端再跟後台設定取交集。
   */
  function ttsRoutes(speechLanguage: string | null): string[] {
    const needsTaiwanese = speechLanguage === TAIWANESE_ROUTE && taiwaneseAvailable.value && !taiwaneseOn.value
    return needsTaiwanese ? [...active.value, TAIWANESE_ROUTE] : active.value
  }

  /** 每次 ASR 上傳附加的表單欄位。 */
  function asrFormFields(): Record<string, string> {
    return { project_id: projectId(), language_routes: active.value.join(',') }
  }

  /**
   * 這一輪要用的 TTS provider：專案有台語、而且這句要念台語（使用者講台語，或選了台語回答），
   * 才換 CosyVoice（會把漢字轉成台文；VoxCPM 照字唸，Brain 的台語回答是華語文字，
   * 唸出來會是華語）。打字、快速問答、講華語都照原本選的。原本就是 VoxCPM／CosyVoice 不動。
   */
  function ttsProviderFor(
    provider: string,
    speechLanguage: string | null,
  ): { provider: string; switched: boolean } {
    if (
      !taiwaneseAvailable.value
      || speechLanguage !== TAIWANESE_ROUTE
      || TAIWANESE_TTS_PROVIDERS.includes(provider)
    ) {
      return { provider, switched: false }
    }
    return { provider: TAIWANESE_TTS_PROVIDERS[0], switched: true }
  }

  return {
    available, active, ready, taiwaneseOn, taiwaneseAvailable, setActive, load, asrFormFields, ttsRoutes, ttsProviderFor,
  }
}
