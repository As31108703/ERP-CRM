<script setup lang="ts">
import { onMounted, ref } from "vue";
import type { DevSummary } from "../../api/types";
import { erpErrorMessage } from "../shared/production/errors";
import { fetchSummary } from "./developerApi";

/**
 * 給老闆看的一句話（`GET /api/v1/developer/summary`）：最近 24 小時官網送來幾張訂單、幾次通知送不到。
 * 有送不到的通知時，請老闆把「進階」交給官網工程師。
 */
const summary = ref<DevSummary | null>(null);
const loaded = ref(false);
const error = ref("");

async function load(): Promise<void> {
  error.value = "";
  try {
    summary.value = await fetchSummary();
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

defineExpose({ reload: load });
onMounted(() => void load());
</script>

<template>
  <section class="ppage__section dev-summary" data-testid="dev-summary">
    <h2 class="ppage__section-title">官網連線</h2>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <p v-else-if="!loaded || !summary" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="summary.failures_24h > 0" class="dev-summary__line dev-summary__line--warn" role="status">
      有 {{ summary.failures_24h }} 次通知送不到官網，請把下面的『進階』交給官網工程師。
    </p>
    <p v-else class="dev-summary__line" role="status">
      官網連線正常，最近 24 小時送來 {{ summary.orders_24h }} 張訂單，{{ summary.failures_24h }} 次通知失敗。
    </p>
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.dev-summary__line {
  margin: 0;
  font-size: 1.05rem;
  padding: 8px 12px;
  border-left: 3px solid var(--ok, var(--accent));
}
.dev-summary__line--warn {
  border-left-color: var(--warn, var(--danger));
}
</style>
