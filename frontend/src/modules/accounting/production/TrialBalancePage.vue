<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import type { AccOption } from "./components/accountingApi";
import { fetchTrialBalanceBases, type Query, thisMonth, toMonthInput, toPeriod } from "./components/ledgerApi";
import ReportFrame from "./components/ReportFrame.vue";

/**
 * 試算表：期間（起訖月份）與計算方式（本期發生額或累計餘額，選項名稱由後端給）。
 * 借貸合計不相等時由外框顯示紅色警告。
 */
const bases = shallowRef<AccOption[]>([]);
const ready = ref(false);
const from = ref(toMonthInput(thisMonth()));
const to = ref(toMonthInput(thisMonth()));
const basis = ref("");
const applied = ref<Query>([]);

function apply(): void {
  applied.value = [
    ["from", toPeriod(from.value)],
    ["to", toPeriod(to.value)],
    ["basis", basis.value],
  ];
}

onMounted(async () => {
  try {
    bases.value = await fetchTrialBalanceBases();
  } catch {
    // 讀不到選項時不提供切換，由後端用預設的計算方式
    bases.value = [];
  }
  basis.value = bases.value[0]?.value ?? "";
  apply();
  ready.value = true;
});
</script>

<template>
  <ReportFrame v-if="ready" kind="trial-balance" :query="applied" @apply="apply">
    <template #filters>
      <label class="field">
        <span class="field__label">從哪個月</span>
        <input v-model="from" type="month" data-testid="tb-from" />
      </label>
      <label class="field">
        <span class="field__label">到哪個月</span>
        <input v-model="to" type="month" data-testid="tb-to" />
      </label>
      <label v-if="bases.length" class="field">
        <span class="field__label">計算方式</span>
        <select v-model="basis" data-testid="tb-basis">
          <option v-for="b in bases" :key="b.value" :value="b.value">{{ b.label }}</option>
        </select>
      </label>
    </template>
  </ReportFrame>
</template>
