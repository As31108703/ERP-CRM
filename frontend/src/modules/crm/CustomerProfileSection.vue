<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { ApiError, get } from "../../api/client";
import type { CustomerProfile } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import { erpErrorMessage } from "../shared/production/errors";
import { dollarsToMinor, minorToDollars } from "../shared/production/qty";

/** 客戶的交易資料（統一編號、發票抬頭、收貨地址、收款天數、信用額度）。舊客戶可能還沒有，第一次儲存才建立。 */
const props = defineProps<{ customerId: string; customerVersion: number; writable: boolean }>();

const store = useWorkspaceStore();
const URL_ = `/api/v1/crm/customers/${encodeURIComponent(props.customerId)}/profile`;
const loaded = ref(false);
const version = ref(props.customerVersion);
const error = ref("");
const saved = ref(false);
const v = reactive({ tax_id: "", invoice_title: "", shipping_address: "", payment_terms_days: "", credit_limit: "" });

onMounted(async () => {
  try {
    const p = await get<CustomerProfile>(URL_);
    v.tax_id = p.tax_id ?? "";
    v.invoice_title = p.invoice_title ?? "";
    v.shipping_address = p.shipping_address ?? "";
    v.payment_terms_days = p.payment_terms_days === null || p.payment_terms_days === undefined ? "" : String(p.payment_terms_days);
    v.credit_limit = minorToDollars(p.credit_limit_minor);
    if (typeof p.row_version === "number") version.value = p.row_version;
  } catch (err) {
    // 舊客戶還沒有交易資料：顯示空白表單
    if (!(err instanceof ApiError && err.code === "profile_missing")) error.value = erpErrorMessage(err);
  }
  loaded.value = true;
});

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  saved.value = false;
  const days = v.payment_terms_days.trim();
  if (days && !/^\d{1,3}$/.test(days)) {
    error.value = "收款天數請填整數。";
    return;
  }
  const credit = v.credit_limit.trim();
  const creditMinor = credit ? dollarsToMinor(credit) : null;
  if (credit && creditMinor === null) {
    error.value = "信用額度請填數字，最多兩位小數。";
    return;
  }
  const body = {
    tax_id: v.tax_id.trim() || null,
    invoice_title: v.invoice_title.trim() || null,
    shipping_address: v.shipping_address.trim() || null,
    payment_terms_days: days ? Number(days) : null,
    credit_limit_minor: creditMinor,
  };
  const res = await store.run("PATCH", URL_, body, { localError: true, recordVersion: version.value });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  saved.value = true;
}
</script>

<template>
  <form v-if="loaded" class="ppage__form" novalidate data-testid="profile-form" @submit.prevent="submit">
    <h3 class="ppage__section-title">交易資料</h3>
    <label class="field">
      <span class="field__label">統一編號</span>
      <input v-model="v.tax_id" type="text" maxlength="8" :disabled="!writable" data-testid="profile-field-tax_id" />
    </label>
    <label class="field">
      <span class="field__label">發票抬頭</span>
      <input v-model="v.invoice_title" type="text" maxlength="200" :disabled="!writable" data-testid="profile-field-invoice_title" />
    </label>
    <label class="field">
      <span class="field__label">收貨地址</span>
      <input v-model="v.shipping_address" type="text" maxlength="200" :disabled="!writable" data-testid="profile-field-shipping_address" />
    </label>
    <label class="field">
      <span class="field__label">收款天數</span>
      <input v-model="v.payment_terms_days" type="text" inputmode="numeric" maxlength="3" :disabled="!writable" data-testid="profile-field-payment_terms_days" />
    </label>
    <label class="field">
      <span class="field__label">信用額度（元）</span>
      <input v-model="v.credit_limit" type="text" inputmode="decimal" :disabled="!writable" data-testid="profile-field-credit_limit" />
    </label>
    <p v-if="error" class="ppage__error" role="alert" data-testid="profile-error">{{ error }}</p>
    <p v-if="saved" class="ppage__ok" data-testid="profile-saved">已儲存。</p>
    <div v-if="writable" class="ppage__actions">
      <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="profile-save">儲存交易資料</button>
    </div>
  </form>
</template>

<style scoped src="../company/prod.css"></style>
