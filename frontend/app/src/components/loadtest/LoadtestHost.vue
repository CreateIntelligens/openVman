<script setup lang="ts">
import { computed } from "vue"

// 主持人開關頁的路由骨架：開放／關閉壓測、選測試專案、QR、加入人數，之後補上（docs/plans/loadtest.md）。
const entryUrl = computed(() => {
  const prefix = window.location.pathname.startsWith("/openvman/") ? "/openvman" : ""
  return `${window.location.origin}${prefix}/loadtest`
})
</script>

<template>
  <main class="loadtest-state">
    <section class="loadtest-card">
      <h1>壓測主持</h1>
      <p>開放／關閉壓測、測試專案、QR 與加入人數會放在這裡（尚未實作）。</p>
      <p>同事掃的網址：<code>{{ entryUrl }}</code></p>
    </section>
  </main>
</template>

<style scoped>
.loadtest-state {
  min-height: 100dvh;
  display: grid;
  place-items: center;
  padding: 6vw;
  background: var(--bg);
  color: var(--text);
  font-family: var(--ov-font-ui);
}

.loadtest-card {
  max-width: 36rem;
  text-align: center;
}
</style>
