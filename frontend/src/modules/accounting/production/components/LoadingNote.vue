<script setup lang="ts">
/**
 * 第一次讀取還沒回來時的一行「讀取中…」（會計各頁共用，和傳票頁一致）。
 * 由頁面決定什麼時候顯示（通常是「還沒有資料也還沒有錯誤」）。
 */
withDefaults(defineProps<{ testid?: string }>(), { testid: "loading" });
</script>

<template>
  <p class="loading-note" role="status" :data-testid="testid">讀取中…</p>
</template>

<style scoped>
.loading-note {
  margin: 0;
  color: var(--ink-dim);
  font-size: 0.9rem;
}
</style>
