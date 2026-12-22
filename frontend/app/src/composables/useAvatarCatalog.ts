/**
 * useAvatarCatalog — Vue 3 composable that reads the available Avatar
 * characters from the backend (`GET /api/v1/avatar`).
 *
 * The app previously only ever connected with a fixed persona_id and had no
 * way to discover which visual characters exist. This composable exposes that
 * list so callers can let the user pick a character (the chosen `char_id` is
 * what `useOpenVmanAvatarRuntime.loadCharacter()` expects).
 *
 * Pure parsing/error logic lives in `useAvatarCatalogCore.ts` so it can be
 * unit-tested without a Vue runtime.
 */
import { ref, readonly, type Ref } from 'vue'
import { apiFetch } from '../api/http'
import {
       DEFAULT_AVATAR_CATALOG_ENDPOINT,
       createLatestRequestGuard,
       parseAvatarCatalog,
       applyMouthEngines,
       withinMs,
       fetchErrorMessage,
       type AvatarCharacter,
} from './useAvatarCatalogCore'

export { DEFAULT_AVATAR_CATALOG_ENDPOINT, type AvatarCharacter }

/** The character list waits this long for the engine settings, like the SDK does. */
const MOUTH_ENGINES_TIMEOUT_MS = 2_000

export interface AvatarCatalogOptions {
       /** Override the catalog endpoint (default: '/api/v1/avatar'). */
       endpoint?: string
       /** Inject a fetch implementation (default: centralized cookie API). */
       fetchImpl?: typeof fetch
}

export interface AvatarCatalog {
       characters: Readonly<Ref<AvatarCharacter[]>>
       loading: Readonly<Ref<boolean>>
       error: Readonly<Ref<string | null>>
       /** Fetch the catalog. Call explicitly — not run automatically in setup. */
       load: (projectId?: string) => Promise<void>
}

export function useAvatarCatalog(options: AvatarCatalogOptions = {}): AvatarCatalog {
       const endpoint = options.endpoint ?? DEFAULT_AVATAR_CATALOG_ENDPOINT
       const doFetch = options.fetchImpl ?? apiFetch

       const characters = ref<AvatarCharacter[]>([])
       const loading = ref(false)
       const error = ref<string | null>(null)
       const guard = createLatestRequestGuard()

       async function load(projectId?: string): Promise<void> {
              const ticket = guard.start()
              loading.value = true
              error.value = null
              try {
                     const url = projectId
                            ? `${endpoint}${endpoint.includes('?') ? '&' : '?'}project_id=${encodeURIComponent(projectId)}`
                            : endpoint
                     const res = await doFetch(url)
                     if (!guard.isLatest(ticket)) return
                     if (!res.ok) {
                            // Keep the previous list to avoid flicker on transient failures.
                            error.value = fetchErrorMessage({ status: res.status })
                            return
                     }
                     const body = await res.json().catch(() => null)
                     if (!guard.isLatest(ticket)) return
                     const parsed = parseAvatarCatalog(body)
                     // 嘴型設定在獨立端點（`GET /api/v1/avatar` 的格式不變）；取不到或太慢就全部維持原版。
                     const query = url.includes('?') ? url.slice(url.indexOf('?')) : ''
                     const engines = await withinMs(
                            doFetch(`${endpoint.split('?')[0]}/mouth-engines${query}`)
                                   .then((r) => (r.ok ? r.json() : null)),
                            MOUTH_ENGINES_TIMEOUT_MS,
                     )
                     if (!guard.isLatest(ticket)) return
                     characters.value = applyMouthEngines(parsed, engines)
              } catch (err) {
                     if (guard.isLatest(ticket)) error.value = fetchErrorMessage(err)
              } finally {
                     if (guard.isLatest(ticket)) loading.value = false
              }
       }

       return {
              characters: readonly(characters) as Readonly<Ref<AvatarCharacter[]>>,
              loading: readonly(loading),
              error: readonly(error),
              load,
       }
}
