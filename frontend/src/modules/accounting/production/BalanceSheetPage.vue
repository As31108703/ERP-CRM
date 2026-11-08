<script setup lang="ts">
import { ref, watch } from "vue";
import { type Query, thisMonth, toMonthInput, toPeriod } from "./components/ledgerApi";
import ReportFrame from "./components/ReportFrame.vue";

/**
 * 資產負債表：算到哪個月底、含決算調整（預設含，勾選一改就重新讀取）。
 * 資產、負債、權益的段落與「本期損益」都由後端算好。
 */
const asOf = ref(toMonthInput(thisMonth()));
const adjustments = ref(true);
const applied = ref<Query>(build());

function build(): Query {
  return [
    ["as_of", toPeriod(asOf.value)],
    ["include_adjustments", String(adjustments.value)],
  ];
}
function apply(): void {
  applied.value = build();
}
watch(adjustments, apply);
</script>

<template>
  <ReportFrame kind="balance-sheet" :query="applied" @apply="apply">
    <template #filters>
      <label class="field">
        <span class="field__label">算到哪個月底</span>
        <input v-model="asOf" type="month" data-testid="bs-as-of" />
      </label>
      <label class="ppage__check">
        <input v-model="adjustments" type="checkbox" data-testid="report-include-adjustments" />
        含決算調整
      </label>
    </template>
  </ReportFrame>
</template>

<style scoped src="../../company/prod.css"></style>
