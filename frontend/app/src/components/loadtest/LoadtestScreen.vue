<script setup lang="ts">
// 路由骨架：會戰開關、免登入進場與問答回報見 docs/plans/loadtest-battle.md，之後補上。
// 補上之前一律顯示「沒有進行中的會戰」，不打任何 API。
</script>

<template>
  <main class="loadtest-state" role="status">
    <section class="loadtest-card">
      <h1>壓測會戰</h1>
      <p>目前沒有進行中的會戰，請等主持人開始後再掃一次。</p>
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
