<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { ApiError, get } from "../../../api/client";
import type { MutationResult } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { dollarsToMinor, isQty } from "../../shared/production/qty";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { consumerBody, consumerProblem, EINV_API, emptyConsumer, invoicePath, SETUP_PATH } from "./api";
import ConsumerOptions from "./ConsumerOptions.vue";
import "./einvoice.css";

/**
 * 手動開立（給沒有訂單的銷售，例如服務收入）。只問「買方有沒有統編」、品項與金額、單價含稅或未稅；
 * 載具與捐贈收在「消費者選項」（載具類別由這頁讀一次後傳入）。單價以「分」送出；稅別選項與名稱來自後端（`/erp/options`）。
 * 檢查不通過時後端直接回 422，訊息照登；電子發票還沒啟用（409 `einvoice_not_live`）時，有 `einvoice:manage` 的另給設定連結。
 */
const router = useRouter();
const store = useWorkspaceStore();
const { options } = useErpOptions();
/** 設定精靈要 `einvoice:manage`（與路由的權限相同）；沒有權限時不給連結，免得點了被擋回來。 */
const canManage = computed(() => (store.companyView?.permissions ?? []).includes("einvoice:manage"));

type Row = { description: string; qty: string; price: string; tax_type: string };
const hasTaxId = ref<"" | "yes" | "no">("");
const taxId = ref("");
const buyerName = ref("");
const buyerAddress = ref("");
const buyerEmail = ref("");
const includesTax = ref(true);
const rows = ref<Row[]>([{ description: "", qty: "1", price: "", tax_type: "" }]);
const consumer = ref(emptyConsumer());
const remark = ref("");
const error = ref("");
const errorCode = ref("");
/** 後端給的提醒（啟用會計時：會自動入帳、開帳日會鎖住），照原文顯示。 */
const notes = ref<string[]>([]);
onMounted(async () => {
  try {
    notes.value = (await get<{ notes: string[] }>(EINV_API.manualNotes)).notes;
  } catch {
    notes.value = [];
  }
});

const taxTypes = computed(() => options.value.tax_types);
/** 稅別預設選後端清單的第一個（後端依序列出，第一個是一般應稅）。 */
const defaultTax = (): string => taxTypes.value[0]?.value ?? "";
watch(taxTypes, () => {
  for (const r of rows.value) if (!r.tax_type) r.tax_type = defaultTax();
});

function chooseBuyer(value: "yes" | "no"): void {
  hasTaxId.value = value;
  // 有統編的發票通常報未稅價，沒有統編的通常報含稅價；使用者可以再改
  includesTax.value = value === "no";
}

function addRow(): void {
  rows.value.push({ description: "", qty: "1", price: "", tax_type: defaultTax() });
}
function removeRow(i: number): void {
  if (rows.value.length > 1) rows.value.splice(i, 1);
}

function buildLines(): { description: string; qty: string; unit_price_minor: number; tax_type?: string }[] | string {
  const out = [];
  for (const [i, r] of rows.value.entries()) {
    const n = i + 1;
    if (!r.description.trim() && !r.price.trim()) continue;
    if (!r.description.trim()) return `第 ${n} 列要填品名。`;
    if (!isQty(r.qty.trim(), true)) return `第 ${n} 列的數量請填大於 0 的數字（最多 4 位小數）。`;
    const minor = dollarsToMinor(r.price);
    if (minor === null) return `第 ${n} 列的單價請填金額（元，最多兩位小數）。`;
    out.push({ description: r.description.trim(), qty: r.qty.trim(), unit_price_minor: minor, ...(r.tax_type ? { tax_type: r.tax_type } : {}) });
  }
  return out.length ? out : "請至少填一列品項。";
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  errorCode.value = "";
  if (!hasTaxId.value) {
    error.value = "請先選擇買方有沒有統編。";
    return;
  }
  const lines = buildLines();
  if (typeof lines === "string") {
    error.value = lines;
    return;
  }
  const body: Record<string, unknown> = { price_includes_tax: includesTax.value, lines };
  if (hasTaxId.value === "yes") {
    if (!/^\d{8}$/.test(taxId.value.trim())) {
      error.value = "統編是 8 位數字。";
      return;
    }
    body.buyer_tax_id = taxId.value.trim();
    if (buyerName.value.trim()) body.buyer_name = buyerName.value.trim();
    if (buyerAddress.value.trim()) body.buyer_address = buyerAddress.value.trim();
  } else {
    const problem = consumerProblem(consumer.value, options.value.einvoice_carrier_types);
    if (problem) {
      error.value = problem;
      return;
    }
    Object.assign(body, consumerBody(consumer.value));
  }
  if (buyerEmail.value.trim()) body.buyer_email = buyerEmail.value.trim();
  if (remark.value.trim()) body.remark = remark.value.trim();
  const res = await store.run<MutationResult>("POST", EINV_API.invoices, body, { localError: true });
  if (res === null) {
    const err = store.lastError;
    errorCode.value = err instanceof ApiError ? err.code : "";
    error.value = err ? erpErrorMessage(err) : store.error;
    return;
  }
  if (typeof res.result === "string") await router.push(invoicePath(res.result));
}
</script>

<template>
  <div class="ppage" data-testid="page-einv-issue">
    <PageHead code="EIV" title="手動開立發票" lead="給沒有訂單的銷售，例如服務收入。有訂單或出貨單的，出貨時系統會自動開立。">
      <RouterLink to="/erp/einvoice/invoices" class="btn">回發票清單</RouterLink>
    </PageHead>

    <div v-if="notes.length" class="ppage__section" role="note" data-testid="einv-manual-notes">
      <p v-for="(n, i) in notes" :key="i" class="ppage__lead">{{ n }}</p>
    </div>

    <form class="ppage__section einv-issue" novalidate data-testid="einv-issue-form" @submit.prevent="submit">
      <fieldset class="ppage__checks">
        <legend>買方有沒有統編？</legend>
        <label class="ppage__check"><input type="radio" name="has-tax-id" :checked="hasTaxId === 'yes'" data-testid="einv-buyer-b2b" @change="chooseBuyer('yes')" />有統編（公司行號）</label>
        <label class="ppage__check"><input type="radio" name="has-tax-id" :checked="hasTaxId === 'no'" data-testid="einv-buyer-b2c" @change="chooseBuyer('no')" />沒有統編（一般消費者）</label>
      </fieldset>

      <template v-if="hasTaxId === 'yes'">
        <label class="field"><span class="field__label">買方統編</span><input v-model="taxId" type="text" inputmode="numeric" maxlength="8" data-testid="einv-tax-id" /></label>
        <label class="field"><span class="field__label">買方名稱</span><input v-model="buyerName" type="text" maxlength="200" data-testid="einv-buyer-name" /></label>
        <label class="field"><span class="field__label">買方地址（要紙本時填）</span><input v-model="buyerAddress" type="text" maxlength="200" data-testid="einv-buyer-address" /></label>
      </template>
      <label v-if="hasTaxId" class="field">
        <span class="field__label">買方 Email（寄發票通知，可不填）</span>
        <input v-model="buyerEmail" type="email" maxlength="200" data-testid="einv-buyer-email" />
      </label>

      <fieldset class="ppage__checks">
        <legend>單價含稅還是未稅？</legend>
        <label class="ppage__check"><input type="radio" name="includes-tax" :checked="includesTax" data-testid="einv-price-gross" @change="includesTax = true" />單價含稅</label>
        <label class="ppage__check"><input type="radio" name="includes-tax" :checked="!includesTax" data-testid="einv-price-net" @change="includesTax = false" />單價未稅</label>
      </fieldset>

      <fieldset class="einv-issue__lines" data-testid="einv-lines-form">
        <legend>品項與金額</legend>
        <div v-for="(r, i) in rows" :key="i" class="einv-issue__row" :data-testid="`einv-line-${i}`">
          <label class="field einv-issue__desc"><span class="field__label">品名</span><input v-model="r.description" type="text" maxlength="256" :data-testid="`einv-line-desc-${i}`" /></label>
          <label class="field"><span class="field__label">數量</span><input v-model="r.qty" type="text" inputmode="decimal" :data-testid="`einv-line-qty-${i}`" /></label>
          <label class="field"><span class="field__label">單價（元）</span><input v-model="r.price" type="text" inputmode="decimal" :data-testid="`einv-line-price-${i}`" /></label>
          <label v-if="taxTypes.length" class="field">
            <span class="field__label">稅別</span>
            <select v-model="r.tax_type" :data-testid="`einv-line-tax-${i}`">
              <option v-for="t in taxTypes" :key="t.value" :value="t.value">{{ t.label }}</option>
            </select>
          </label>
          <button v-if="rows.length > 1" type="button" class="btn btn--sm" :data-testid="`einv-line-remove-${i}`" @click="removeRow(i)">刪除這列</button>
        </div>
        <button type="button" class="btn btn--sm" data-testid="einv-line-add" @click="addRow">再加一列</button>
      </fieldset>

      <ConsumerOptions v-if="hasTaxId === 'no'" v-model="consumer" :types="options.einvoice_carrier_types" testid="einv-consumer" />

      <label class="field"><span class="field__label">備註（可不填）</span><input v-model="remark" type="text" maxlength="200" data-testid="einv-remark" /></label>

      <div v-if="error" class="ppage__error" role="alert" data-testid="einv-issue-error">
        <p>{{ error }}</p>
        <RouterLink v-if="errorCode === 'einvoice_not_live' && canManage" :to="SETUP_PATH" data-testid="einv-setup-link">電子發票設定</RouterLink>
      </div>
      <div class="einv-issue__submit">
        <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="einv-issue-submit">開立發票</button>
      </div>
    </form>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-issue {
  max-width: 720px;
}
.einv-issue__lines {
  display: grid;
  gap: 10px;
  margin: 0;
  padding: 8px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.einv-issue__row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: flex-end;
  padding-bottom: 8px;
  border-bottom: 1px dashed var(--line);
}
.einv-issue__row .field {
  flex: 1 1 110px;
  min-width: 0;
}
.einv-issue__row .einv-issue__desc {
  flex: 3 1 220px;
}
.einv-issue__submit {
  display: flex;
  justify-content: flex-end;
}
.ppage__error p {
  margin: 0 0 4px;
}
@media (max-width: 760px) {
  .einv-issue__submit {
    position: sticky;
    bottom: 0;
    z-index: 2;
    padding: 8px 0;
    background: var(--bg, var(--surface));
    border-top: 1px solid var(--line);
  }
  .einv-issue__submit .btn--primary {
    flex: 1;
  }
}
</style>
