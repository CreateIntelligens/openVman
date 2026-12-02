<script setup lang="ts">
// 路由骨架。之後這裡改成：拿到暫時開放的工作階段後，直接顯示原本的官方前台（App.vue）並打開壓測模式，
// 不另做一份頁面。在那之前一律顯示「沒有開放」，不打任何 API。規劃見 docs/plans/loadtest.md。
</script>

<template>
  <main class="loadtest-state" role="status">
    <section class="loadtest-card">
      <h1>壓測</h1>
      <p>目前沒有開放壓測，請等主持人開放後再掃一次。</p>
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
  max-width: 30rem;
  text-align: center;
}
</style>
