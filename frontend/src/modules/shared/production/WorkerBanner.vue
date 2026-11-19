<script setup lang="ts">
import { onMounted, ref } from "vue";
import { get } from "../../../api/client";
import type { HealthResponse } from "../../../api/types";

/**
 * 背景工作程序暫停時的提示（讀 `/api/health` 的 `worker_ok`；讀不到時不顯示）。
 * `message` 讓各頁用貼近自己的說法（例如開發者頁的「背景同步」）。
 */
withDefaults(defineProps<{ message?: string }>(), { message: "背景作業暫停中，請聯絡系統管理員。" });
const paused = ref(false);
onMounted(async () => {
  try {
    const h = await get<HealthResponse>("/api/health");
    paused.value = h.worker_ok === false;
  } catch {
    paused.value = false;
  }
});
</script>

<template>
  <p v-if="paused" class="erp-void" role="status" data-testid="worker-paused">{{ message }}</p>
</template>
