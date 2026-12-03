<script setup lang="ts">
import { onMounted, ref } from "vue"

import { joinLoadtest, type JoinResult } from "../../api/loadtest"
import { publicPrefix } from "../../loadtestRoute"

const props = defineProps<{ ended?: boolean }>()
const state = ref<JoinResult | { kind: "joining" }>({ kind: "joining" })

function goHome(): void {
  window.location.replace(`${publicPrefix(window.location.pathname)}/`)
}

async function join(replaceExisting = false): Promise<void> {
  if (props.ended) return
  state.value = { kind: "joining" }
  const result = await joinLoadtest(replaceExisting)
  if (result.kind === "joined") goHome()
  else state.value = result
}

onMounted(() => void join())
</script>

<template>
  <main class="loadtest-state">
    <section class="loadtest-card">
      <h1 v-if="!ended">壓測</h1>
      <p v-if="ended" role="status">這場壓測已經結束，謝謝參與。</p>
      <p v-else-if="state.kind === 'joining'" role="status">正在加入壓測…</p>
      <template v-else-if="state.kind === 'closed'">
        <p role="status">目前沒有開放壓測，請等主持人開放後再掃一次。</p>
        <div class="loadtest-actions">
          <button type="button" @click="join()">重新整理</button>
        </div>
      </template>
      <template v-else-if="state.kind === 'signed-in-elsewhere'">
        <p role="status">這台裝置已經登入其他帳號。繼續會登出那個帳號，改用壓測帳號。</p>
        <div class="loadtest-actions">
          <button type="button" @click="join(true)">繼續</button>
          <button class="secondary" type="button" @click="goHome">取消</button>
        </div>
      </template>
      <template v-else-if="state.kind === 'error'">
        <p role="alert">{{ state.message }}</p>
        <div class="loadtest-actions">
          <button type="button" @click="join()">重試</button>
        </div>
      </template>
    </section>
  </main>
</template>

<style scoped src="./loadtest.css"></style>

<style scoped>
.loadtest-card {
  max-width: 30rem;
  text-align: center;
}

.loadtest-actions {
  justify-content: center;
}
</style>
