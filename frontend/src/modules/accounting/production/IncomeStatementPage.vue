<script setup lang="ts">
import { ref, watch } from "vue";
import { type Query, thisMonth, toMonthInput, toPeriod } from "./components/ledgerApi";
import ReportFrame from "./components/ReportFrame.vue";

/**
 * 損益表：起訖月份、與去年同期比較、含決算調整（預設含）。兩個勾選一改就重新讀取，月份按「查詢」才套用。
 * 段落（營業收入、營業成本、毛利…）與每列樣式都由後端給。
 */
const from = ref(toMonthInput(thisMonth()));
const to = ref(toMonthInput(thisMonth()));
const compare = ref(false);
const adjustments = ref(true);
const applied = ref<Query>(build());

function build(): Query {
  return [
    ["from", toPeriod(from.value)],
    ["to", toPeriod(to.value)],
    ["compare_last_year", String(compare.value)],
    ["include_adjustments", String(adjustments.value)],
  ];
}
function apply(): void {
  applied.value = build();
}
watch([compare, adjustments], apply);
</script>

<template>
  <ReportFrame kind="income" :query="applied" @apply="apply">
    <template #filters>
      <label class="field">
        <span class="field__label">從哪個月</span>
        <input v-model="from" type="month" data-testid="income-from" />
      </label>
      <label class="field">
        <span class="field__label">到哪個月</span>
        <input v-model="to" type="month" data-testid="income-to" />
      </label>
      <label class="ppage__check">
        <input v-model="compare" type="checkbox" data-testid="report-compare-last-year" />
        和去年同期比較
      </label>
      <label class="ppage__check">
        <input v-model="adjustments" type="checkbox" data-testid="report-include-adjustments" />
        含決算調整
      </label>
    </template>
  </ReportFrame>
</template>

<style scoped src="../../company/prod.css"></style>
