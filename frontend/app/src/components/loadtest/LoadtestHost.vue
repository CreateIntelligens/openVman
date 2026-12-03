<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue"

import { ApiError, fetchJson } from "../../api/http"
import {
  buildOpenBody,
  cleanupLoadtest,
  closeLoadtest,
  formatRemaining,
  getLoadtestStatus,
  openLoadtest,
  type LoadtestOpenForm,
  type LoadtestStatus,
  type OpenLoadtestBody,
} from "../../api/loadtest"
import type { ProjectResourceItem } from "../../composables/useAvatarBootstrap"
import type { TtsProvider } from "../../composables/useTtsStreamer"
import { publicPrefix } from "../../loadtestRoute"
import { buildTtsVoiceOptions } from "../../utils/settingsOptions"
import CustomSelect from "../controls/CustomSelect.vue"

const resourceFields = [
  { key: "character_id", kind: "avatar_character", label: "人物", empty: "（不使用）" },
  { key: "mascot_id", kind: "avatar_mascot", label: "小助理", empty: "（不使用）" },
  { key: "background_id", kind: "avatar_background", label: "背景", empty: "（預設）" },
] as const

type ResourceKind = typeof resourceFields[number]["kind"]
type ProjectResources = Partial<Record<ResourceKind, ProjectResourceItem[]>> & {
  defaults?: Partial<Record<ResourceKind | "custom_voice", string | null>>
}
interface ProjectSummary {
  project_id: string
  label: string
}

const { origin, pathname } = window.location
const entryUrl = `${origin}${publicPrefix(pathname)}/loadtest`
const form = reactive<LoadtestOpenForm>({
  project_id: "",
  character_id: "",
  mascot_id: "",
  background_id: "",
  voice_provider: "",
  voice_id: "",
  duration_minutes: 120,
})
const status = ref<LoadtestStatus | null>(null)
const remaining = ref(0)
const busy = ref(false)
const confirmingClose = ref(false)
const statusError = ref("")
const projectsError = ref("")
const resourcesError = ref("")
const actionError = ref("")
const notice = ref("")
const projects = ref<ProjectSummary[] | null>(null)
const resources = ref<ProjectResources | null>(null)
const providers = ref<TtsProvider[]>([])

const projectOptions = computed(() =>
  (projects.value ?? []).map(({ project_id, label }) => ({ value: project_id, label })),
)
const resourceOptions = computed(() => resourceFields.map((field) => ({
  ...field,
  options: [
    { value: "", label: field.empty },
    ...(resources.value?.[field.kind] ?? []).flatMap((item) => item.resource_id ? [{
      value: item.resource_id,
      label: item.label || item.resource_id,
      in_project_scope: item.in_project_scope,
    }] : []),
  ],
})))
const providerOptions = computed(() =>
  providers.value.map(({ id, name }) => ({ value: id, label: name })),
)
const voiceOptions = computed(() =>
  buildTtsVoiceOptions(providers.value.find(({ id }) => id === form.voice_provider)),
)
const projectLabel = computed(() => {
  const id = status.value?.project_id
  return projects.value?.find(({ project_id }) => project_id === id)?.label ?? id ?? "—"
})
const openedByOther = computed(() => !status.value?.opened_by_you && status.value?.project_id === null)
const projectToConfigure = computed(() => status.value?.open === false ? form.project_id : "")
const canOpen = computed(() => Boolean(resources.value && form.voice_provider && form.voice_id))

const lifetime = new AbortController()
let resourcesRequest: AbortController | undefined
let statusRequest: AbortController | undefined
let pollTimer: number
let clockTimer: number
let countdownEnd = 0

function describeError(error: unknown, fallback: string): string {
  if (!(error instanceof ApiError)) return fallback
  if (Array.isArray(error.detail)) {
    return error.detail.map((item) => item?.msg).filter(Boolean).join("、") || fallback
  }
  return error.detail ? error.message : fallback
}

function selectProvider(providerId: string): void {
  const provider = providers.value.find(({ id }) => id === providerId)
  form.voice_provider = providerId
  form.voice_id = provider?.default_voice || provider?.voices[0] || ""
}

async function loadProjects(): Promise<void> {
  projectsError.value = ""
  const { signal } = lifetime
  try {
    const result = await fetchJson<{ projects: ProjectSummary[] }>("/api/v1/projects", { signal })
    if (signal.aborted) return
    projects.value = result.projects
    form.project_id ||= result.projects[0]?.project_id ?? ""
  } catch (error) {
    if (!signal.aborted) projectsError.value = describeError(error, "無法載入專案，請稍後再試。")
  }
}

async function loadProjectOptions(projectId: string): Promise<void> {
  resourcesRequest?.abort()
  resources.value = null
  providers.value = []
  resourcesError.value = ""
  for (const { key } of resourceFields) form[key] = ""
  selectProvider("")
  if (!projectId) return

  resourcesRequest = new AbortController()
  const { signal } = resourcesRequest
  const id = encodeURIComponent(projectId)
  try {
    const [projectResources, projectProviders] = await Promise.all([
      fetchJson<ProjectResources>(`/api/v1/projects/${id}/resources`, { signal }),
      fetchJson<TtsProvider[]>(`/api/v1/tts/providers?project_id=${id}`, { signal }),
    ])
    if (signal.aborted || projectId !== projectToConfigure.value) return
    for (const { key, kind } of resourceFields) {
      // 專案範圍外的預設（ROOT 看得到、壓測帳號用不了）不帶入，免得一開就給到同事拿不到的資源。
      const fallback = projectResources.defaults?.[kind] ?? ""
      const item = projectResources[kind]?.find(({ resource_id }) => resource_id === fallback)
      form[key] = item?.in_project_scope === false ? "" : fallback
    }
    // 這個表單必須授權一個明確的聲音，「自動」沒有可用的聲音。
    providers.value = projectProviders.filter(({ voices }) => voices.length > 0)
    const defaultVoice = projectResources.defaults?.custom_voice
    const preferred = providers.value.find(({ voices }) => defaultVoice && voices.includes(defaultVoice))
    selectProvider(preferred?.id ?? providers.value[0]?.id ?? "")
    resources.value = projectResources
  } catch (error) {
    if (!signal.aborted) resourcesError.value = describeError(error, "無法載入專案資源，請稍後再試。")
  }
}

function updateCountdown(): void {
  remaining.value = Math.max(0, Math.ceil((countdownEnd - performance.now()) / 1000))
}

function applyStatus(next: LoadtestStatus): void {
  if (!next.open || next.opened_at !== status.value?.opened_at) confirmingClose.value = false
  status.value = next
  statusError.value = ""
  countdownEnd = performance.now() + next.remaining_seconds * 1000
  updateCountdown()
}

function stopStatusCheck(): void {
  statusRequest?.abort()
  statusRequest = undefined
}

async function refreshStatus(): Promise<void> {
  if (lifetime.signal.aborted || statusRequest || busy.value) return
  const request = new AbortController()
  statusRequest = request
  try {
    const next = await getLoadtestStatus(request.signal)
    if (!request.signal.aborted) applyStatus(next)
  } catch (error) {
    if (!request.signal.aborted) statusError.value = describeError(error, "無法讀取壓測狀態。")
  } finally {
    if (statusRequest === request) statusRequest = undefined
  }
}

async function runAction(action: () => Promise<void>): Promise<void> {
  if (busy.value) return
  busy.value = true
  // 先前送出的輪詢可能比較晚回來，不能蓋掉管理操作的結果。
  stopStatusCheck()
  actionError.value = ""
  notice.value = ""
  let conflict = false
  try {
    await action()
  } catch (error) {
    conflict = error instanceof ApiError && error.status === 409
    actionError.value = conflict
      ? "已經有一場壓測開放中"
      : describeError(error, "無法完成壓測操作，請稍後再試。")
  } finally {
    busy.value = false
  }
  if (conflict) await refreshStatus()
}

function openSession(): void {
  let body: OpenLoadtestBody
  try {
    body = buildOpenBody(form)
  } catch (error) {
    actionError.value = (error as Error).message
    return
  }
  void runAction(async () => applyStatus(await openLoadtest(body)))
}

function removeConversations(action: "close" | "cleanup"): void {
  void runAction(async () => {
    const result = action === "close" ? await closeLoadtest() : await cleanupLoadtest()
    applyStatus(result)
    const deleted = `刪除了 ${result.conversations_deleted} 段壓測對話。`
    notice.value = action === "close" ? `已關閉，${deleted}` : `清除完成，${deleted}`
  })
}

async function copyEntryUrl(): Promise<void> {
  try {
    await navigator.clipboard.writeText(entryUrl)
  } catch {
    // 瀏覽器未開放剪貼簿時，畫面上的網址仍可手動選取。
  }
}

watch(projectToConfigure, loadProjectOptions)
onMounted(() => {
  void refreshStatus()
  void loadProjects()
  pollTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") void refreshStatus()
  }, 5000)
  clockTimer = window.setInterval(updateCountdown, 1000)
})
onUnmounted(() => {
  window.clearInterval(pollTimer)
  window.clearInterval(clockTimer)
  stopStatusCheck()
  lifetime.abort()
  resourcesRequest?.abort()
})
</script>

<template>
  <main class="loadtest-state">
    <section class="loadtest-card">
      <h1>壓測主持</h1>
      <p v-if="actionError" role="alert">{{ actionError }}</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <div v-if="statusError">
        <p role="alert">{{ statusError }}</p>
        <div class="loadtest-actions">
          <button type="button" :disabled="busy" @click="refreshStatus">重新整理</button>
        </div>
      </div>
      <p v-if="!status && !statusError" role="status">正在讀取壓測狀態…</p>

      <template v-if="status?.open">
        <p v-if="openedByOther">由其他管理員開放中</p>
        <dl class="loadtest-summary">
          <div v-if="!openedByOther">
            <dt>專案</dt>
            <dd>{{ projectLabel }}</dd>
          </div>
          <div>
            <dt>剩餘時間</dt>
            <dd class="remaining">{{ formatRemaining(remaining) }}</dd>
          </div>
          <div v-if="!openedByOther">
            <dt>進場次數</dt>
            <dd>{{ status.joins ?? "—" }}</dd>
          </div>
        </dl>

        <template v-if="!openedByOther">
          <div class="entry-link">
            <p>同事掃的網址</p>
            <p class="entry-url">{{ entryUrl }}</p>
            <div class="loadtest-actions">
              <button class="secondary" type="button" @click="copyEntryUrl">複製</button>
            </div>
          </div>
          <p v-if="confirmingClose">關閉後所有人的連線會中斷，這場壓測的對話會被刪除。</p>
          <div class="loadtest-actions">
            <template v-if="confirmingClose">
              <button type="button" :disabled="busy" @click="removeConversations('close')">
                確定關閉
              </button>
              <button class="secondary" type="button" :disabled="busy" @click="confirmingClose = false">
                取消
              </button>
            </template>
            <button v-else type="button" :disabled="busy" @click="confirmingClose = true">關閉</button>
          </div>
        </template>
      </template>

      <form v-else-if="status" class="loadtest-form" @submit.prevent="openSession">
        <div>
          <div>專案</div>
          <CustomSelect
            v-model="form.project_id"
            :options="projectOptions"
            :disabled="busy || !projectOptions.length"
            aria-label="專案"
            placeholder="選擇專案"
          />
          <template v-if="projectsError">
            <p role="alert">{{ projectsError }}</p>
            <div class="loadtest-actions">
              <button type="button" @click="loadProjects">重試專案清單</button>
            </div>
          </template>
          <p v-else-if="!projects" role="status">正在載入專案…</p>
          <p v-else-if="!projects.length">沒有可用的專案。</p>
        </div>

        <template v-if="form.project_id">
          <div v-if="resourcesError">
            <p role="alert">{{ resourcesError }}</p>
            <div class="loadtest-actions">
              <button type="button" @click="loadProjectOptions(form.project_id)">重試專案資源</button>
            </div>
          </div>
          <p v-else-if="!resources" role="status">正在載入專案資源…</p>
          <template v-else>
            <div v-for="field in resourceOptions" :key="field.key">
              <div>{{ field.label }}</div>
              <CustomSelect
                v-model="form[field.key]"
                :options="field.options"
                :disabled="busy"
                :aria-label="field.label"
              />
            </div>
            <div>
              <div>語音引擎</div>
              <CustomSelect
                :model-value="form.voice_provider"
                :options="providerOptions"
                :disabled="busy || !providerOptions.length"
                aria-label="語音引擎"
                placeholder="沒有可選的語音引擎"
                @update:model-value="selectProvider"
              />
            </div>
            <div>
              <div>聲音</div>
              <CustomSelect
                v-model="form.voice_id"
                :options="voiceOptions"
                :disabled="busy || !voiceOptions.length"
                aria-label="聲音"
                placeholder="沒有可選的聲音"
              />
            </div>
          </template>
        </template>

        <label>
          時長（分鐘）
          <input v-model.number="form.duration_minutes" type="number" step="any" required :disabled="busy" />
        </label>
        <div class="loadtest-actions">
          <button type="submit" :disabled="busy || !canOpen">開放</button>
        </div>
      </form>

      <section v-if="status && status.cleanup_pending > 0" class="cleanup">
        <p>還有 {{ status.cleanup_pending }} 場壓測的對話沒清掉（多半是 Brain 暫時連不上）。</p>
        <div class="loadtest-actions">
          <button class="secondary" type="button" :disabled="busy" @click="removeConversations('cleanup')">
            清除
          </button>
        </div>
      </section>
    </section>
  </main>
</template>

<style scoped src="./loadtest.css"></style>

<style scoped>
.loadtest-card {
  max-width: 40rem;
  text-align: start;
}

.loadtest-form {
  display: flex;
  flex-direction: column;
  gap: 0.875rem;
}

.loadtest-form input {
  display: block;
  width: 100%;
  min-height: var(--ov-touch-target);
  padding: 0.4rem 0.875rem;
  border: var(--hairline) solid var(--line);
  border-radius: 0.5rem;
  background: var(--bg-soft);
  color: var(--text);
  font: inherit;
}

.loadtest-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.5rem 2rem;
}

.loadtest-summary dd {
  margin: 0;
  font-size: 1.25rem;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.loadtest-summary .remaining {
  font-size: 2rem;
  font-variant-numeric: tabular-nums;
}

.loadtest-summary dt,
.entry-link > :first-child {
  color: var(--text-soft);
}

.entry-url {
  margin-block: 0;
  font-size: 1.25rem;
  font-weight: 700;
  overflow-wrap: anywhere;
}

.cleanup {
  margin-block-start: 1.5rem;
  border-block-start: var(--hairline) solid var(--line);
}
</style>
