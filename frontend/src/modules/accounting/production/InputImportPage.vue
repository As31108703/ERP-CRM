<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { VatPeriodListItem } from "../../../api/types";
import PageHead from "../../shared/PageHead.vue";
import ImportWizard, { type Batch } from "../../shared/production/ImportWizard.vue";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import { asApiError } from "./components/accountingApi";
import { fetchVatPeriods } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";

/**
 * 匯入大平台進項發票（`/erp/accounting/input-docs/import?vat_period=`）：共用的檔案匯入精靈，種類 `input_invoice`，
 * 參數是這份檔案屬於哪一個營業稅期。問題句子由後端每列的 `message` 提供。匯入完成後回進項發票頁看核對結果。
 */
const route = useRoute();
const periods = shallowRef<VatPeriodListItem[]>([]);
const periodsError = ref<ApiError | null>(null);
const vatPeriod = ref(typeof route.query.vat_period === "string" ? route.query.vat_period : "");
const result = ref<Batch | null>(null);
const wizardKey = ref(0);

const params = computed<Record<string, unknown>>(() => ({ vat_period: vatPeriod.value }));
const resultPath = computed(() => `/erp/accounting/input-docs?vat_period=${encodeURIComponent(vatPeriod.value)}`);

function again(): void {
  result.value = null;
  wizardKey.value += 1;
}

onMounted(async () => {
  try {
    periods.value = await fetchVatPeriods();
    if (!vatPeriod.value && periods.value.length) vatPeriod.value = periods.value[0].period;
  } catch (err) {
    periodsError.value = asApiError(err, "讀不到營業稅期，請稍後再試。");
  }
});
</script>

<template>
  <div class="ppage" data-testid="page-input-import">
    <PageHead code="IN" title="匯入大平台進項發票" lead="把財政部電子發票整合服務平台下載的進項發票檔丟進來，系統會和帳上的進項憑證逐張核對。">
      <RouterLink :to="resultPath" class="btn btn--ghost">回進項發票</RouterLink>
    </PageHead>
    <WorkerBanner />
    <PlainError :error="periodsError" testid="input-import-periods-error" />
    <section v-if="!result" class="ppage__section">
      <label class="field">
        <span class="field__label">這份檔案是哪一期的？</span>
        <select v-model="vatPeriod" data-testid="input-import-period" @change="again">
          <option v-for="p in periods" :key="p.period" :value="p.period">{{ p.period_label }}</option>
        </select>
      </label>
      <ImportWizard v-if="vatPeriod" :key="wizardKey" kind="input_invoice" :params="params" @done="result = $event" />
    </section>
    <section v-else class="ppage__section" data-testid="input-import-result">
      <h2 class="ppage__section-title">匯入完成</h2>
      <p v-for="n in result.notices ?? []" :key="n" class="ppage__meta">{{ n }}</p>
      <div class="ppage__actions">
        <RouterLink :to="resultPath" class="btn btn--primary" data-testid="input-import-open">看核對結果</RouterLink>
        <button type="button" class="btn" @click="again">再匯入另一份</button>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
