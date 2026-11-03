<script setup lang="ts">
/**
 * 正式環境標示：頂列（與帳號頁）固定顯示，提醒這裡是真實營運資料。
 * 顏色刻意不跟主題：六種配色、深淺色下都是同一組高對比的紅底白字。
 */
</script>

<template>
  <span class="prod-badge" data-testid="env-production" title="正式環境：這裡是真實的營運資料">正式環境</span>
</template>

<style scoped>
.prod-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 10px;
  font-size: 0.75rem;
  font-weight: 700;
  letter-spacing: 0.12em;
  white-space: nowrap;
  color: #ffffff;
  background: #b3122e;
  border: 1px solid #ffffff;
  border-radius: 999px;
  box-shadow: 0 0 0 1px #b3122e;
}
</style>
