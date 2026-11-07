<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { DailyReport } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { docPath } from "../../shared/production/routes";
import "../../shared/production/erp.css";
import { DAILY_REPORT_FOOTNOTE, dailyXlsxUrl, fetchDailyReport, materialsText, rangeError, reportQuery, todayIso, type DailyQuery } from "./mfgReports";

/**
 * 生產日報表：依日期列出每張工單當天的領料（含倒扣料）、發料到協力廠、退料、完工數量與工時。
 * 只計已過帳、未作廢的單據。
 * 區間最多 92 天（超過時後端回錯誤並說明）。`?from=&to=` 可由其他頁連進來。
 */
const route = useRoute();
const q = reactive<DailyQuery>({ from: String(route.query.from ?? todayIso()), to: String(route.query.to ?? todayIso()) });
const data = ref<DailyReport | null>(null);
const loading = ref(false);
const error = ref("");
let seq = 0;

const printTo = computed(() => `/erp/manufacturing/daily-report/print?${reportQuery({ ...q })}`);

async function load(): Promise<void> {
  const mine = ++seq;
  error.value = "";
  const range = rangeError(q.from, q.to);
  if (range) {
    error.value = range;
    loading.value = false;
    return;
  }
  loading.value = true;
  try {
    const res = await fetchDailyReport({ ...q });
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

async function exportXlsx(): Promise<void> {
  const range = rangeError(q.from, q.to);
  if (range) {
    error.value = range;
    return;
  }
  const msg = await downloadFile(dailyXlsxUrl({ ...q }), `生產日報表_${q.from}_${q.to}.xlsx`);
  if (msg) error.value = msg;
}

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-daily-report">
    <PageHead code="DPR" title="生產日報表" lead="每天每張工單領了多少料、退了多少料、完工多少、花了多少工時。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate @submit.prevent="load">
        <label class="field"><span class="field__label">從</span><input v-model="q.from" type="date" data-testid="daily-from" /></label>
        <label class="field"><span class="field__label">到</span><input v-model="q.to" type="date" data-testid="daily-to" /></label>
        <button type="submit" class="btn btn--primary" data-testid="daily-search">查詢</button>
      </form>
      <p class="ppage__meta">一次最多查 92 天。</p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="daily-error">{{ error }}</p>
      <template v-if="data">
        <div class="ppage__actions">
          <RouterLink :to="printTo" class="btn" data-testid="daily-print">列印版面</RouterLink>
          <button type="button" class="btn" data-testid="daily-xlsx" @click="exportXlsx">匯出 Excel</button>
        </div>
        <p v-if="!data.days.length" class="ppage__empty">這段期間沒有領料、退料或完工入庫。</p>
        <section v-for="d in data.days" :key="d.date" class="daily-day" :data-testid="`daily-day-${d.date}`">
          <h2 class="ppage__section-title">{{ d.date }}</h2>
          <div class="daily-scroll">
            <table class="erp-lines">
              <thead><tr><th>工單</th><th>主件</th><th>領料</th><th>發料到協力廠</th><th>退料</th><th>完工數量</th><th>工時</th></tr></thead>
              <tbody>
                <tr v-for="r in d.rows" :key="r.work_order_id" data-testid="daily-row">
                  <td><RouterLink v-if="docPath('mfg_work_order', r.work_order_id)" :to="docPath('mfg_work_order', r.work_order_id)!">{{ r.doc_no }}</RouterLink></td>
                  <td>{{ r.item_name }}</td>
                  <td data-testid="daily-issued">{{ materialsText(r.issued) }}</td>
                  <td data-testid="daily-sent">{{ materialsText(r.sent) }}</td>
                  <td data-testid="daily-returned">{{ materialsText(r.returned) }}</td>
                  <td class="num">{{ fmtQty(String(r.fg_qty ?? "0")) }}</td>
                  <td class="num">{{ r.labor_hours ? fmtQty(r.labor_hours) : "" }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </template>
      <p v-else-if="loading" class="ppage__meta">讀取中…</p>
      <p class="ppage__meta" data-testid="daily-footnote">{{ DAILY_REPORT_FOOTNOTE }}</p>
    </section>
  </div>
</template>

<style scoped>
.daily-day {
  display: grid;
  gap: 6px;
}
.daily-scroll {
  overflow-x: auto;
}
</style>
<style scoped src="../../company/prod.css"></style>
