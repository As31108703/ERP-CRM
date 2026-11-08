<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import type { WipLedgerRow } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { COST_PARTS, costPart, costTotal, monthLabel } from "../../costing/production/woCost";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchWipLedger, type WipQuery } from "./mfgReports";

/** 在製品明細帳的列印版面；「列印／另存 PDF」呼叫瀏覽器的列印。 */
const route = useRoute();
const store = useWorkspaceStore();
const rows = ref<WipLedgerRow[] | null>(null);
const footnote = ref<string | null>(null);
const error = ref("");
const company = computed(() => store.companyView?.company ?? null);
const query = computed<WipQuery>(() => ({ from: String(route.query.from ?? ""), to: String(route.query.to ?? ""), work_order_id: String(route.query.work_order_id ?? "") }));
const period = computed(() => `${query.value.from ? monthLabel(query.value.from) : "最早"} 至 ${query.value.to ? monthLabel(query.value.to) : "最近"}`);

onMounted(async () => {
  try {
    const res = await fetchWipLedger(query.value);
    rows.value = res.rows;
    footnote.value = res.footnote;
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
});
function print(): void {
  window.print();
}
</script>

<template>
  <div class="mprint">
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <div class="mprint__bar">
      <button type="button" class="btn btn--primary" data-testid="wip-print-button" @click="print">列印／另存 PDF</button>
    </div>
    <article v-if="rows" class="mprint__sheet" data-testid="wip-print-sheet">
      <header>
        <h1>{{ company?.name }}</h1>
        <h2>在製品明細帳</h2>
        <p>期間 {{ period }}</p>
      </header>
      <table>
        <thead>
          <tr>
            <th rowspan="2">月份</th><th rowspan="2">工單</th><th rowspan="2">商品</th><th rowspan="2">期初</th>
            <th :colspan="COST_PARTS.length">本月投入</th>
            <th rowspan="2">轉出</th><th rowspan="2">生產損失</th><th rowspan="2">期末</th>
          </tr>
          <tr><th v-for="p in COST_PARTS" :key="p.key">{{ p.head }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in rows" :key="`${r.yyyymm}-${r.work_order_id}`">
            <td>{{ monthLabel(r.yyyymm) }}</td>
            <td>{{ r.doc_no }}</td>
            <td>{{ r.item_name ?? "" }}</td>
            <td>{{ formatCents(costTotal(r.open)) }}</td>
            <td v-for="p in COST_PARTS" :key="p.key">{{ formatCents(costPart(r.in, p.key)) }}</td>
            <td>{{ formatCents(costTotal(r.out)) }}</td>
            <td>{{ formatCents(r.loss_minor ?? 0) }}</td>
            <td>{{ formatCents(costTotal(r.end)) }}</td>
          </tr>
        </tbody>
      </table>
      <footer v-if="footnote" class="mprint__foot" data-testid="wip-print-footnote">{{ footnote }}</footer>
    </article>
  </div>
</template>

<style scoped>
.mprint { max-width: 1000px; margin: 0 auto; padding: 16px; display: grid; gap: 12px; }
.mprint__sheet table { width: 100%; border-collapse: collapse; }
.mprint__foot { margin-top: 16px; font-size: 0.85rem; }
.mprint__sheet th, .mprint__sheet td { border-bottom: 1px solid var(--line); padding: 6px; text-align: left; }
@media print {
  .mprint__bar { display: none; }
  .mprint { padding: 0; }
}
</style>
