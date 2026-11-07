<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { formatCents } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { fetchLedger, openingRows, type LedgerData, type LedgerQuery } from "./ledger";

/** 存貨明細帳的列印版面；「列印／另存 PDF」呼叫瀏覽器的列印。 */
const route = useRoute();
const store = useWorkspaceStore();
const data = ref<LedgerData | null>(null);
const error = ref("");
const company = computed(() => store.companyView?.company ?? null);
const query = computed<LedgerQuery>(() => ({
  item_id: String(route.query.item_id ?? ""),
  warehouse_id: String(route.query.warehouse_id ?? ""),
  item_type: String(route.query.item_type ?? ""),
  from: String(route.query.from ?? ""),
  to: String(route.query.to ?? ""),
}));
const showAmount = computed(() => (data.value?.rows ?? []).some((r) => r.amount_minor !== undefined && r.amount_minor !== null));
const period = computed(() => (query.value.from || query.value.to ? `${query.value.from || "最早"} 至 ${query.value.to || "今天"}` : "全部期間"));

onMounted(async () => {
  try {
    data.value = await fetchLedger(query.value);
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
});
function print(): void {
  window.print();
}
</script>

<template>
  <div class="lprint">
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <div class="lprint__bar">
      <button type="button" class="btn btn--primary" data-testid="ledger-print-button" @click="print">列印／另存 PDF</button>
    </div>
    <article v-if="data" class="lprint__sheet" data-testid="ledger-print">
      <header>
        <h1>{{ company?.name }}</h1>
        <h2>存貨明細帳</h2>
        <p v-if="data.item?.name">商品 {{ [data.item.code, data.item.name].filter(Boolean).join(" ") }}</p>
        <p>期間 {{ period }}</p>
      </header>
      <table>
        <thead><tr><th>日期</th><th>單號</th><th>摘要</th><th>入庫</th><th>出庫</th><th>結存</th><th v-if="showAmount">金額</th></tr></thead>
        <tbody>
          <tr v-for="o in openingRows(data)" :key="o.key"><td colspan="5">{{ o.label }}</td><td>{{ fmtQty(o.qty) }}</td><td v-if="showAmount"></td></tr>
          <tr v-for="(r, i) in data.rows" :key="i">
            <td>{{ r.date }}</td>
            <td>{{ r.doc_no }}</td>
            <td>{{ r.summary }}</td>
            <td>{{ r.in_qty ? fmtQty(r.in_qty) : "" }}</td>
            <td>{{ r.out_qty ? fmtQty(r.out_qty) : "" }}</td>
            <td>{{ fmtQty(r.balance_qty) }}</td>
            <td v-if="showAmount">{{ r.amount_minor !== undefined && r.amount_minor !== null ? formatCents(r.amount_minor) : "" }}</td>
          </tr>
        </tbody>
      </table>
    </article>
  </div>
</template>

<style scoped>
.lprint { max-width: 900px; margin: 0 auto; padding: 16px; display: grid; gap: 12px; }
.lprint__sheet table { width: 100%; border-collapse: collapse; }
.lprint__sheet th, .lprint__sheet td { border-bottom: 1px solid var(--line); padding: 6px; text-align: left; }
@media print {
  .lprint__bar { display: none; }
  .lprint { padding: 0; }
}
</style>
