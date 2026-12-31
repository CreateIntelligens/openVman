/**
 * useAvatarCatalogCore — pure, Vue-free helpers for the avatar catalog.
 *
 * These are split out from `useAvatarCatalog.ts` so they can be unit-tested
 * by transpiling + importing this module directly (the app has no Vue test
 * runtime). The composable wraps these helpers with reactive state.
 */

/** Backend endpoint that lists available Avatar characters. */
export const DEFAULT_AVATAR_CATALOG_ENDPOINT = '/api/v1/avatar'

/** One Avatar character as returned by `GET /api/v1/avatar`. */
export interface AvatarCharacter {
       char_id: string
       label: string
       has_video: boolean
       has_data: boolean
       size_bytes: number
       updated_at: string
       in_project_scope?: boolean
       /** Set by applyMouthEngines from `GET /api/v1/avatar/mouth-engines`; the catalog list itself never carries it. */
       mouth_engine?: 'v2' | 'gnm'
       /** The engines this account may pick for itself; absent when it may not choose. */
       mouth_engine_choices?: MouthEngineChoice[]
}

export type MouthEngineChoice = 'original' | 'v2'

export function isMouthEngineChoice(value: unknown): value is MouthEngineChoice {
       return value === 'original' || value === 'v2'
}

/**
 * The engine a character is shown with: the account's own choice where the
 * backend offers it for this character, else what an admin set.
 */
export function mouthEngineFor(character: Pick<AvatarCharacter, 'mouth_engine' | 'mouth_engine_choices'> | undefined, choice: string) {
       if (isMouthEngineChoice(choice) && character?.mouth_engine_choices?.includes(choice)) return choice
       return character?.mouth_engine ?? 'original'
}

function asRecord(value: unknown): Record<string, unknown> {
       return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function normalizeCharacter(raw: unknown): AvatarCharacter | null {
       const rec = asRecord(raw)
       const charId = typeof rec.char_id === 'string' ? rec.char_id.trim() : ''
       if (!charId) return null
       const label = typeof rec.label === 'string' && rec.label.trim() ? rec.label : charId
       return {
              char_id: charId,
              label,
              has_video: rec.has_video === true,
              has_data: rec.has_data === true,
              size_bytes: typeof rec.size_bytes === 'number' ? rec.size_bytes : 0,
              updated_at: typeof rec.updated_at === 'string' ? rec.updated_at : '',
              in_project_scope: typeof rec.in_project_scope === 'boolean' ? rec.in_project_scope : undefined,
       }
}

/**
 * Extract a clean list of characters from a `GET /api/v1/avatar` body.
 * Tolerates missing/garbage fields: malformed entries are dropped, and a
 * missing `characters` array yields `[]` rather than throwing.
 */
export function parseAvatarCatalog(body: unknown): AvatarCharacter[] {
       const list = asRecord(body).characters
       if (!Array.isArray(list)) return []
       return list
              .map(normalizeCharacter)
              .filter((c): c is AvatarCharacter => c !== null)
}

/**
 * Mark the characters an admin switched to the v2 or gnm engine.
 * Reads `GET /api/v1/avatar/mouth-engines` (`{ engines: { [char_id]: { mouth_engine } } }`);
 * a missing or malformed body leaves every character on the original engine.
 */
export function applyMouthEngines(characters: AvatarCharacter[], body: unknown): AvatarCharacter[] {
       const engines = asRecord(asRecord(body).engines)
       return characters.map((character) => {
              const info = asRecord(engines[character.char_id])
              if (Array.isArray(info.choices)) character = { ...character, mouth_engine_choices: info.choices.filter(isMouthEngineChoice) }
              if (info.mouth_engine === 'v2' && info.has_render_data === true) return { ...character, mouth_engine: 'v2' as const }
              if (info.mouth_engine === 'gnm' && info.has_gnm_data === true) return { ...character, mouth_engine: 'gnm' as const }
              return character
       })
}

/** Build a human-readable error message from an HTTP response or thrown error. */
export function fetchErrorMessage(failure: { status: number } | unknown): string {
       const rec = asRecord(failure)
       if (typeof rec.status === 'number') {
              return `無法載入角色清單（HTTP ${rec.status}）`
       }
       if (failure instanceof Error) {
              return `無法載入角色清單：${failure.message}`
       }
       return '無法載入角色清單'
}

/**
 * Keep only the newest of overlapping catalog requests.
 *
 * 開機時繪製流程在專案決定前就先抓一次（不帶專案），專案決定後又帶專案抓一次；
 * 前一次較晚回來時會把專案專屬的人物蓋掉，所以只採用最後發出的那次。
 */
export function createLatestRequestGuard(): { start: () => number; isLatest: (ticket: number) => boolean } {
       let latest = 0
       return {
              start: () => ++latest,
              isLatest: (ticket: number) => ticket === latest,
       }
}

/** The value of an optional request, or null when it fails or takes longer than `ms`. */
export function withinMs<T>(request: Promise<T>, ms: number): Promise<T | null> {
       return new Promise((resolve) => {
              const timer = setTimeout(() => resolve(null), ms)
              request
                     .then(resolve, () => resolve(null))
                     .finally(() => clearTimeout(timer))
       })
}
