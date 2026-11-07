<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { WipLedgerRow } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { formatCents } from "../../../lib/twd";
import { COST_PARTS, costPart, costTotal, monthLabel, toYyyymm } from "../../costing/production/woCost";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { docPath } from "../../shared/production/routes";
import "../../shared/production/erp.css";
import { fetchWipLedger, januaryOf, rangeError, reportQuery, thisMonth, wipXlsxUrl, type WipQuery } from "./mfgReports";

/**
 * 在製品明細帳：已結算月份每張工單的期初、本月投入（料、工、費、委外）、轉出、生產損失與期末在製成本。
 * 資料來自成本結算（沒結算的月份不會出現）。`?from=YYYYMM&to=YYYYMM&work_order_id=` 可由其他頁連進來。
 */
const route = useRoute();
const monthInput = (yyyymm: string): string => (/^\d{6}$/.test(yyyymm) ? `${yyyymm.slice(0, 4)}-${yyyymm.slice(4)}` : "");
const f = reactive({
  from: monthInput(String(route.query.from ?? januaryOf())),
  to: monthInput(String(route.query.to ?? thisMonth())),
});
const workOrderId = ref(String(route.query.work_order_id ?? ""));
const rows = ref<WipLedgerRow[] | null>(null);
/** 後端的欄位說明（照原文顯示）。 */
const footnote = ref<string | null>(null);
const loading = ref(false);
const error = ref("");
let seq = 0;

const query = computed<WipQuery>(() => ({ from: toYyyymm(f.from), to: toYyyymm(f.to), work_order_id: workOrderId.value }));
const printTo = computed(() => `/erp/manufacturing/wip-ledger/print?${reportQuery({ ...query.value })}`);

async function load(): Promise<void> {
  const mine = ++seq;
  error.value = rangeError(query.value.from, query.value.to);
  if (error.value) {
    loading.value = false;
    return;
  }
  loading.value = true;
  try {
    const res = await fetchWipLedger(query.value);
    if (mine === seq) {
      rows.value = res.rows;
      footnote.value = res.footnote;
    }
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

async function exportXlsx(): Promise<void> {
  error.value = rangeError(query.value.from, query.value.to);
  if (error.value) return;
  const msg = await downloadFile(wipXlsxUrl(query.value), `在製品明細帳_${query.value.from}-${query.value.to}.xlsx`);
  if (msg) error.value = msg;
}

function showAll(): void {
  workOrderId.value = "";
  void load();
}

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-wip-ledger">
    <PageHead code="WIP" title="在製品明細帳" lead="每張工單每個月的在製成本：上月結轉、本月投入的料工費、完工轉出與月底剩下的在製品。只列已結算的月份。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate @submit.prevent="load">
        <label class="field"><span class="field__label">從</span><input v-model="f.from" type="month" data-testid="wip-from" /></label>
        <label class="field"><span class="field__label">到</span><input v-model="f.to" type="month" data-testid="wip-to" /></label>
        <button type="submit" class="btn btn--primary" data-testid="wip-search">查詢</button>
      </form>
      <p v-if="workOrderId" class="ppage__meta">只看一張工單。<button type="button" class="btn btn--sm btn--ghost" data-testid="wip-all" @click="showAll">顯示全部工單</button></p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="wip-error">{{ error }}</p>
      <template v-if="rows">
        <div class="ppage__actions">
          <RouterLink :to="printTo" class="btn" data-testid="wip-print">列印版面</RouterLink>
          <button type="button" class="btn" data-testid="wip-xlsx" @click="exportXlsx">匯出 Excel</button>
        </div>
        <p v-if="!rows.length" class="ppage__empty">這段期間沒有已結算的工單成本。月份要先完成成本結算才會出現。</p>
        <div v-else class="wip-scroll">
          <table class="erp-lines" data-testid="wip-table">
            <thead>
              <tr>
                <th rowspan="2">月份</th>
                <th rowspan="2">工單</th>
                <th rowspan="2">商品</th>
                <th rowspan="2">期初</th>
                <th :colspan="COST_PARTS.length">本月投入</th>
                <th rowspan="2">轉出</th>
                <th rowspan="2">生產損失</th>
                <th rowspan="2">期末</th>
              </tr>
              <tr><th v-for="p in COST_PARTS" :key="p.key">{{ p.head }}</th></tr>
            </thead>
            <tbody>
              <tr v-for="r in rows" :key="`${r.yyyymm}-${r.work_order_id}`" data-testid="wip-row">
                <td>{{ monthLabel(r.yyyymm) }}</td>
                <td><RouterLink v-if="docPath('mfg_work_order', r.work_order_id)" :to="docPath('mfg_work_order', r.work_order_id)!">{{ r.doc_no }}</RouterLink></td>
                <td>{{ r.item_name ?? "" }}</td>
                <td class="num">{{ formatCents(costTotal(r.open)) }}</td>
                <td v-for="p in COST_PARTS" :key="p.key" class="num">{{ formatCents(costPart(r.in, p.key)) }}</td>
                <td class="num">{{ formatCents(costTotal(r.out)) }}</td>
                <td class="num">{{ formatCents(r.loss_minor ?? 0) }}</td>
                <td class="num" data-testid="wip-end">{{ formatCents(costTotal(r.end)) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
      <p v-else-if="loading" class="ppage__meta">讀取中…</p>
      <p v-if="footnote" class="ppage__meta" data-testid="wip-footnote">{{ footnote }}</p>
    </section>
  </div>
</template>

<style scoped>
.wip-scroll {
  overflow-x: auto;
}
</style>
<style scoped src="../../company/prod.css"></style>
