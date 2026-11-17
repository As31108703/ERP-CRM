<script setup lang="ts">
import { ref } from "vue";
import { type Query, thisMonth } from "./components/ledgerApi";
import ReportFrame from "./components/ReportFrame.vue";

/** 權益變動表：選會計年度；股本、資本公積、保留盈餘等的期初、本期增減、期末由後端依權益類科目算好。 */
const year = ref(thisMonth().slice(0, 4));
const applied = ref<Query>(build());

function build(): Query {
  return [["fiscal_year", year.value.trim()]];
}
function apply(): void {
  applied.value = build();
}
</script>

<template>
  <ReportFrame kind="equity" :query="applied" @apply="apply">
    <template #filters>
      <label class="field">
        <span class="field__label">會計年度</span>
        <input v-model="year" type="text" inputmode="numeric" maxlength="4" size="6" data-testid="equity-year" />
      </label>
    </template>
  </ReportFrame>
</template>
