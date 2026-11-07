<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import type { DailyReport } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { DAILY_REPORT_FOOTNOTE, fetchDailyReport, materialsText, type DailyQuery } from "./mfgReports";

/** 生產日報表的列印版面（每天一個區塊）；「列印／另存 PDF」呼叫瀏覽器的列印。 */
const route = useRoute();
const store = useWorkspaceStore();
const data = ref<DailyReport | null>(null);
const error = ref("");
const company = computed(() => store.companyView?.company ?? null);
const query = computed<DailyQuery>(() => ({ from: String(route.query.from ?? ""), to: String(route.query.to ?? "") }));

onMounted(async () => {
  try {
    data.value = await fetchDailyReport(query.value);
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
      <button type="button" class="btn btn--primary" data-testid="daily-print-button" @click="print">列印／另存 PDF</button>
    </div>
    <article v-if="data" class="mprint__sheet" data-testid="daily-print-sheet">
      <header>
        <h1>{{ company?.name }}</h1>
        <h2>生產日報表</h2>
        <p>期間 {{ query.from }} 至 {{ query.to }}</p>
      </header>
      <section v-for="d in data.days" :key="d.date" class="mprint__day">
        <h3>{{ d.date }}</h3>
        <table>
          <thead><tr><th>工單</th><th>主件</th><th>領料</th><th>發料到協力廠</th><th>退料</th><th>完工數量</th><th>工時</th></tr></thead>
          <tbody>
            <tr v-for="r in d.rows" :key="r.work_order_id">
              <td>{{ r.doc_no }}</td>
              <td>{{ r.item_name }}</td>
              <td>{{ materialsText(r.issued) }}</td>
              <td>{{ materialsText(r.sent) }}</td>
              <td>{{ materialsText(r.returned) }}</td>
              <td>{{ fmtQty(String(r.fg_qty ?? "0")) }}</td>
              <td>{{ r.labor_hours ? fmtQty(r.labor_hours) : "" }}</td>
            </tr>
          </tbody>
        </table>
      </section>
      <p v-if="!data.days.length">這段期間沒有領料、退料或完工入庫。</p>
      <footer class="mprint__foot" data-testid="daily-print-footnote">{{ DAILY_REPORT_FOOTNOTE }}</footer>
    </article>
  </div>
</template>

<style scoped>
.mprint { max-width: 1000px; margin: 0 auto; padding: 16px; display: grid; gap: 12px; }
.mprint__sheet table { width: 100%; border-collapse: collapse; }
.mprint__sheet th, .mprint__sheet td { border-bottom: 1px solid var(--line); padding: 6px; text-align: left; }
.mprint__day { break-inside: avoid; }
.mprint__foot { margin-top: 16px; font-size: 0.85rem; }
@media print {
  .mprint__bar { display: none; }
  .mprint { padding: 0; }
}
</style>
