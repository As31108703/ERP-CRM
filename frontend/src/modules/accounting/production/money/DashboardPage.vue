<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import type { ApiError } from "../../../../api/client";
import type { DashboardOut } from "../../../../api/types";
import PageHead from "../../../shared/PageHead.vue";
import { asApiError } from "../components/accountingApi";
import { dashboardCards, fetchDashboard } from "../components/ledgerApi";
import PlainError from "../components/PlainError.vue";
import LoadingNote from "../components/LoadingNote.vue";
import { yuan } from "../components/voucherApi";

/**
 * 老闆看板：本月營收、毛利、現金與銀行、客戶欠我們、我們欠別人。每張卡片一個大數字加後端寫好的一句話；
 * 卡片標題也由後端給。沒有權限看的數字後端不會給（例如業務只有應收、應付兩張），畫面只顯示收到的。
 * 成本還沒結算時毛利旁標「暫估」。後端一張卡片也沒給（這個身分沒有可看的數字）時顯示一句說明。
 */
const data = shallowRef<DashboardOut | null>(null);
const error = ref<ApiError | null>(null);

onMounted(async () => {
  try {
    data.value = await fetchDashboard();
  } catch (err) {
    error.value = asApiError(err, "讀不到看板數字，請稍後再試。");
  }
});

const cards = computed(() => (data.value ? dashboardCards(data.value) : []));
</script>

<template>
  <div class="ppage" data-testid="page-dashboard">
    <PageHead code="DASH" title="老闆看板" lead="這個月賺多少、手上有多少錢、誰還欠我們、我們還欠誰。" />
    <PlainError :error="error" testid="dash-error" />
    <LoadingNote v-if="!data && !error" testid="dash-loading" />
    <p v-if="data && !error && cards.length === 0" class="ppage__empty" data-testid="dash-empty">目前沒有你可以看的看板數字。</p>
    <ul v-if="cards.length" class="dash-grid">
      <li v-for="c in cards" :key="c.key" class="dash-card" :data-testid="`dash-card-${c.key}`">
        <h2 class="dash-card__title">{{ c.title }}</h2>
        <p class="dash-card__amount">
          <span class="num" data-testid="dash-amount">{{ yuan(c.amount) }}</span> 元
          <span v-if="c.tentative" class="dash-card__tag" data-testid="dash-tentative">暫估</span>
        </p>
        <p class="dash-card__sentence" data-testid="dash-sentence">{{ c.sentence }}</p>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
<style scoped>
.dash-grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 12px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr));
}
.dash-card {
  display: grid;
  gap: 6px;
  align-content: start;
  padding: 14px 16px;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--surface);
}
.dash-card__title {
  margin: 0;
  font-size: 0.95rem;
  color: var(--ink-dim);
}
.dash-card__amount {
  margin: 0;
  font-size: 1.6rem;
  font-weight: 600;
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 6px;
}
.dash-card__tag {
  font-size: 0.8rem;
  font-weight: normal;
  color: var(--warn);
  border: 1px solid var(--warn);
  border-radius: 999px;
  padding: 0 8px;
}
.dash-card__sentence {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
