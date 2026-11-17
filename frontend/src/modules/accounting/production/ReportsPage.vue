<script setup lang="ts">
import { computed, type Component } from "vue";
import { RouterLink, useRoute } from "vue-router";
import PageHead from "../../shared/PageHead.vue";
import BalanceSheetPage from "./BalanceSheetPage.vue";
import { type ReportKind, REPORT_KINDS } from "./components/ledgerApi";
import EquityChangesPage from "./EquityChangesPage.vue";
import IncomeStatementPage from "./IncomeStatementPage.vue";
import TrialBalancePage from "./TrialBalancePage.vue";

/**
 * 報表：試算表、損益表、資產負債表、權益變動表四張，網址 `/erp/accounting/reports/:kind`。
 * 每張報表的數字都可以點開看組成它的傳票；都可以匯出 Excel 與 PDF。
 */
const PAGES: Record<ReportKind, { title: string; page: Component }> = {
  "trial-balance": { title: "試算表", page: TrialBalancePage },
  income: { title: "損益表", page: IncomeStatementPage },
  "balance-sheet": { title: "資產負債表", page: BalanceSheetPage },
  equity: { title: "權益變動表", page: EquityChangesPage },
};

const route = useRoute();
const kind = computed<ReportKind>(() => {
  const k = String(route.params.kind ?? "");
  return (REPORT_KINDS as readonly string[]).includes(k) ? (k as ReportKind) : "trial-balance";
});
</script>

<template>
  <div class="ppage" data-testid="page-reports">
    <PageHead code="RPT" title="報表" lead="每個數字都可以點開，看是哪些傳票組成的。" />
    <nav class="rpt-tabs" aria-label="報表種類">
      <RouterLink
        v-for="k in REPORT_KINDS"
        :key="k"
        :to="`/erp/accounting/reports/${k}`"
        class="btn btn--sm"
        :class="{ 'btn--primary': kind === k }"
        :aria-current="kind === k ? 'page' : undefined"
        :data-testid="`report-tab-${k}`"
      >
        {{ PAGES[k].title }}
      </RouterLink>
    </nav>
    <component :is="PAGES[kind].page" :key="kind" />
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.rpt-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
