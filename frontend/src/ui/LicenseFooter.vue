<script setup lang="ts">
import { computed } from "vue";
import { useLicenseStore } from "../stores/license";

/**
 * 自架版每個畫面的頁尾：授權給誰、方案與到期日（後端的 `footer` 句，照登）。
 * 沒有可用的授權（試用、授權檔無效）時後端給 null，頁尾不顯示。
 */
const license = useLicenseStore();
const footer = computed(() => license.data?.footer ?? null);
</script>

<template>
  <footer v-if="footer" class="lfoot" data-testid="license-footer">{{ footer }}</footer>
</template>

<style scoped>
.lfoot {
  margin-top: calc(var(--gap) * 2);
  padding-top: 10px;
  border-top: 1px solid var(--line);
  font-size: 0.8rem;
  color: var(--ink-dim);
  overflow-wrap: anywhere;
}
</style>
