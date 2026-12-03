import { apiFetch, parseJson } from "./http"

const SESSION_PATH = "/api/v1/loadtest/session"
const JOIN_ERROR = { kind: "error", message: "無法加入壓測，請稍後再試。" } as const

export type JoinResult =
  | { kind: "joined" }
  | { kind: "closed" }
  | { kind: "signed-in-elsewhere" }
  | { kind: "error"; message: string }

export interface LoadtestStatus {
  open: boolean
  entry_path: string
  project_id: string | null
  opened_at: string | null
  closes_at: string | null
  remaining_seconds: number
  opened_by_you: boolean
  joins: number | null
  cleanup_pending: number
}

interface CleanupResult extends LoadtestStatus {
  conversations_deleted: number
}

export interface OpenLoadtestBody {
  project_id: string
  voice_provider: string
  voice_id: string
  character_id?: string
  mascot_id?: string
  background_id?: string
  duration_minutes?: number
}

export type LoadtestOpenForm = Required<Omit<OpenLoadtestBody, "duration_minutes">> & {
  duration_minutes: number | string
}

export async function joinLoadtest(replaceExisting = false): Promise<JoinResult> {
  try {
    const response = await apiFetch("/api/v1/loadtest/join", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(replaceExisting ? { replace_existing: true } : {}),
    })
    if (response.status === 200) return { kind: "joined" }
    if (response.status === 404) return { kind: "closed" }
    if (response.status === 409) return { kind: "signed-in-elsewhere" }
  } catch {
    return JOIN_ERROR
  }
  return JOIN_ERROR
}

export async function getLoadtestStatus(signal?: AbortSignal): Promise<LoadtestStatus> {
  return parseJson(await apiFetch(SESSION_PATH, { signal }))
}

export async function openLoadtest(body: OpenLoadtestBody): Promise<LoadtestStatus> {
  return parseJson(await apiFetch(SESSION_PATH, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }))
}

export async function closeLoadtest(): Promise<CleanupResult> {
  return parseJson(await apiFetch(`${SESSION_PATH}/close`, { method: "POST" }))
}

export async function cleanupLoadtest(): Promise<CleanupResult> {
  return parseJson(await apiFetch(`${SESSION_PATH}/cleanup`, { method: "POST" }))
}

export function formatRemaining(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds))
  const hours = Math.floor(total / 3600)
  const minutes = String(Math.floor(total / 60) % 60).padStart(2, "0")
  const remainder = String(total % 60).padStart(2, "0")
  return hours ? `${hours}:${minutes}:${remainder}` : `${minutes}:${remainder}`
}

export function buildOpenBody(form: LoadtestOpenForm): OpenLoadtestBody {
  const characterId = form.character_id.trim()
  const mascotId = form.mascot_id.trim()
  if (!characterId && !mascotId) throw new Error("人物或小助理至少選一個")

  const minutes = Number(form.duration_minutes)
  return {
    project_id: form.project_id.trim(),
    voice_provider: form.voice_provider.trim(),
    voice_id: form.voice_id.trim(),
    character_id: characterId,
    mascot_id: mascotId,
    background_id: form.background_id.trim(),
    duration_minutes: Math.min(720, Math.max(10, Math.trunc(Number.isNaN(minutes) ? 120 : minutes))),
  }
}
