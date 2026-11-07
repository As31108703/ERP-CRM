<script setup lang="ts">
import { computed } from "vue";
import type { CostChecksManufacturing } from "../../../api/types";

/**
 * 成本結算第 2 步「輸入工費」（公司啟用製造模組時才出現）：本月的直接人工與製造費用，以元輸入；
 * 送出時由結算頁換成分（`labor_minor`、`overhead_minor`）。總帳有記錄時（`conversion_defaults`）預填並說明來源。
 */
const props = defineProps<{ month: string; defaults: CostChecksManufacturing["conversion_defaults"]; error?: string }>();
const labor = defineModel<string>("labor", { required: true });
const overhead = defineModel<string>("overhead", { required: true });

const dollars = (minor: number): string => (minor / 100).toLocaleString("zh-TW", { maximumFractionDigits: 2 });
const note = computed(() => {
  const d = props.defaults;
  if (!d) return "";
  return `這是總帳記錄的 ${Number(props.month.slice(4))} 月直接人工 ${dollars(d.labor_minor)} 元、製造費用 ${dollars(d.overhead_minor)} 元，可以修改。`;
});
</script>

<template>
  <div class="ppage__form" data-testid="conversion-step">
    <p class="ppage__meta">填這個月實際發生的金額（元）；沒有就填 0。系統會依完工入庫的工時分攤到工單，沒有工時時改用材料成本比例。</p>
    <p v-if="note" class="ppage__meta" data-testid="conversion-defaults">{{ note }}</p>
    <label class="field">
      <span class="field__label">直接人工（元） *</span>
      <input v-model="labor" type="text" inputmode="decimal" data-testid="conversion-labor" />
    </label>
    <label class="field">
      <span class="field__label">製造費用（元） *</span>
      <input v-model="overhead" type="text" inputmode="decimal" data-testid="conversion-overhead" />
      <span class="field__hint">例如廠房租金、水電、機器折舊。</span>
    </label>
    <p v-if="error" class="ppage__error" role="alert" data-testid="conversion-error">{{ error }}</p>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
