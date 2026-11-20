<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import PageHead from "../../modules/shared/PageHead.vue";
import { errorText, get, PLATFORM_API, type HealthView } from "../platformApi";

/**
 * 平台健康（`health.read`：營運客服、管理員）：只有跨公司的聚合數字，沒有任何公司的資料。
 * - 背景工作：每個種類排隊中的數量，與最早一筆已到期的工作等了多久；
 * - 事件讀取方：落後的最大事件數與最近 24 小時的處理失敗數；
 * - 最近一次還原演練：狀態、說明、提醒與各項摘要都照登後端的文字（不另外維護標籤）；
 * - 最近 5 分鐘的錯誤率。
 * 工作種類與讀取方名稱是系統代碼，照原樣顯示。
 */
const view = shallowRef<HealthView | null>(null);
const error = ref("");
const loading = ref(false);

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    view.value = await get<HealthView>(PLATFORM_API.health);
  } catch (err) {
    error.value = errorText(err);
  } finally {
    loading.value = false;
  }
}
onMounted(load);

function age(seconds: number): string {
  if (seconds <= 0) return "—";
  if (seconds < 60) return `${seconds} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分鐘`;
  return `${Math.floor(seconds / 3600)} 小時 ${Math.floor((seconds % 3600) / 60)} 分鐘`;
}

const drill = computed(() => view.value?.restore_drill ?? null);
const errorRate = computed(() => {
  const rate = view.value?.error_rate_5m;
  return typeof rate === "number" ? `${(rate * 100).toFixed(2)}%` : null;
});
</script>

<template>
  <div class="pf-page" data-testid="platform-health">
    <PageHead code="PLATFORM · HEALTH" title="平台健康" lead="背景工作、事件處理、還原演練與錯誤率。只有整個平台的數字。">
      <button type="button" class="btn" :disabled="loading" data-testid="health-refresh" @click="load">{{ loading ? "讀取中…" : "重新整理" }}</button>
    </PageHead>
    <p v-if="error" class="pf-error" role="alert" data-testid="health-error">{{ error }}</p>
    <template v-if="view">
      <section class="pf-section" data-testid="health-summary">
        <h2 class="pf-section__title">還原演練與錯誤率</h2>
        <dl class="pf-dl">
          <dt>還原演練</dt>
          <dd data-testid="health-drill">
            <template v-if="!drill">還沒有演練結果。</template>
            <template v-else>
              <span class="pf-kv" :class="drill.status === 'ok' ? 'pf-ok' : 'pf-bad'" data-testid="health-drill-status">{{ drill.status_label }}</span>
              <span v-if="drill.message" class="pf-kv" data-testid="health-drill-message">{{ drill.message }}</span>
              <span v-for="w in drill.warnings" :key="w" class="pf-kv pf-bad" role="alert" data-testid="health-drill-warning">{{ w }}</span>
              <span v-for="item in drill.items" :key="item.label" class="pf-kv" data-testid="health-drill-item">{{ item.label }}：{{ item.value }}</span>
            </template>
          </dd>
          <dt>最近 5 分鐘錯誤率</dt>
          <dd data-testid="health-error-rate">{{ errorRate ?? "尚未提供" }}</dd>
        </dl>
      </section>

      <section class="pf-section" data-testid="health-jobs">
        <h2 class="pf-section__title">背景工作</h2>
        <p v-if="view.jobs.length === 0" class="pf-empty">沒有排隊中的工作。</p>
        <table v-else class="pf-table">
          <caption class="sr-only">排隊中的背景工作</caption>
          <thead>
            <tr>
              <th scope="col">種類</th>
              <th scope="col">排隊中</th>
              <th scope="col">最久等待</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="j in view.jobs" :key="j.kind">
              <td data-label="種類" class="num">{{ j.kind }}</td>
              <td data-label="排隊中" class="pf-num">{{ j.queued }}</td>
              <td data-label="最久等待">{{ age(j.oldest_age_seconds) }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <section class="pf-section" data-testid="health-consumers">
        <h2 class="pf-section__title">事件讀取方</h2>
        <p v-if="view.consumers.length === 0" class="pf-empty">沒有事件讀取方。</p>
        <table v-else class="pf-table">
          <caption class="sr-only">事件讀取方</caption>
          <thead>
            <tr>
              <th scope="col">名稱</th>
              <th scope="col">最多落後</th>
              <th scope="col">24 小時內失敗</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="c in view.consumers" :key="c.name">
              <td data-label="名稱" class="num">{{ c.name }}</td>
              <td data-label="最多落後" class="pf-num">{{ c.max_lag }}</td>
              <td data-label="24 小時內失敗" class="pf-num">{{ c.failures_24h }}</td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>
  </div>
</template>

<style scoped>
.pf-kv {
  display: block;
}
.pf-ok {
  color: var(--ok, inherit);
}
.pf-bad {
  color: var(--danger, inherit);
}
</style>
