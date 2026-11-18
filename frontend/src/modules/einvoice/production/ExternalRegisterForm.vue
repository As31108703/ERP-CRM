<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { EinvReminder } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { EINV_API, wholeYuan, yuan } from "./api";

/**
 * 單張登錄外部發票（§5.7）：在本系統以外開立的電子發票，例如到 momo 加值中心開給 momo 的點數發票。
 * 這張表單只登錄電子發票（`external_kind: "e_invoice"`）；手開、收銀機的發票請用檔案匯入。
 * 稅別的選項與名稱來自後端（`/erp/options` 的 `tax_types`）。從平台提醒打開時預填金額、送出帶 `reminder_id`。
 * 金額是整數元；號碼、統編、金額的檢查由後端回覆，訊息照登。
 */
const props = defineProps<{ reminder?: EinvReminder | null }>();
const emit = defineEmits<{ done: [message: string]; cancel: [] }>();
const store = useWorkspaceStore();
const { options } = useErpOptions();

/** 這張表單登錄的發票種類（後端 `external.EXTERNAL_KINDS` 的電子發票）。 */
const E_INVOICE = "e_invoice";

function blank() {
  return { invoice_no: "", invoice_date: "", tax_type: "", total: "", net: "", tax: "", buyer_tax_id: "", voided: false, customs: false, zero_tax_reason: "" };
}
const form = ref(blank());
const error = ref("");

const taxTypes = computed(() => options.value.tax_types);
watch(
  taxTypes,
  (list) => {
    if (!form.value.tax_type && list.length) form.value.tax_type = list[0].value;
  },
  { immediate: true },
);
watch(
  () => props.reminder,
  (r) => {
    form.value = { ...blank(), tax_type: taxTypes.value[0]?.value ?? "", total: r ? String(r.amount) : "" };
    error.value = "";
  },
  { immediate: true },
);

/** 零稅率要多問通關註記與零稅率原因（後端的稅別代碼）。 */
const zeroRated = computed(() => form.value.tax_type === "zero_rated");

function amount(text: string, what: string, required: boolean): number | null | string {
  if (!text.trim()) return required ? `請填${what}。` : null;
  const n = wholeYuan(text);
  return n === null ? `${what}請填 0 以上的整數元。` : n;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const f = form.value;
  if (!f.invoice_no.trim() || !f.invoice_date) {
    error.value = "請填發票號碼與發票日期。";
    return;
  }
  const total = amount(f.total, "含稅金額", true);
  const net = amount(f.net, "未稅金額", false);
  const tax = amount(f.tax, "稅額", false);
  for (const v of [total, net, tax]) {
    if (typeof v === "string") {
      error.value = v;
      return;
    }
  }
  const body: Record<string, unknown> = { invoice_no: f.invoice_no.trim(), invoice_date: f.invoice_date, external_kind: E_INVOICE, tax_type: f.tax_type, total };
  if (net !== null) body.net = net;
  if (tax !== null) body.tax = tax;
  if (f.buyer_tax_id.trim()) body.buyer_tax_id = f.buyer_tax_id.trim();
  if (f.voided) body.voided = true;
  if (zeroRated.value) {
    body.customs_clearance_mark = f.customs ? "2" : "1";
    if (f.zero_tax_reason.trim()) body.zero_tax_reason = f.zero_tax_reason.trim();
  }
  if (props.reminder) body.reminder_id = props.reminder.id;
  const res = await store.run("POST", EINV_API.external, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  const number = String(body.invoice_no);
  form.value = { ...blank(), tax_type: taxTypes.value[0]?.value ?? "" };
  emit("done", `已登錄發票 ${number}。`);
}
</script>

<template>
  <form class="einv-ext-form" novalidate data-testid="external-form" @submit.prevent="submit">
    <p v-if="reminder" class="erp-void" role="status" data-testid="external-form-reminder">{{ reminder.text }}（{{ yuan(reminder.amount) }} 元）</p>
    <label class="field"><span class="field__label">發票號碼</span><input v-model="form.invoice_no" type="text" maxlength="20" autocomplete="off" placeholder="AB12345678" data-testid="external-no" /></label>
    <label class="field"><span class="field__label">發票日期</span><input v-model="form.invoice_date" type="date" data-testid="external-date" /></label>
    <label v-if="taxTypes.length" class="field">
      <span class="field__label">稅別</span>
      <select v-model="form.tax_type" data-testid="external-tax-type">
        <option v-for="t in taxTypes" :key="t.value" :value="t.value">{{ t.label }}</option>
      </select>
    </label>
    <label class="field"><span class="field__label">含稅金額（元）</span><input v-model="form.total" type="text" inputmode="numeric" data-testid="external-total" /></label>
    <label class="field"><span class="field__label">未稅金額（元，可不填，系統會從含稅金額拆）</span><input v-model="form.net" type="text" inputmode="numeric" data-testid="external-net" /></label>
    <label class="field"><span class="field__label">稅額（元，可不填）</span><input v-model="form.tax" type="text" inputmode="numeric" data-testid="external-tax" /></label>
    <label class="field"><span class="field__label">買方統編（開給公司時填）</span><input v-model="form.buyer_tax_id" type="text" inputmode="numeric" maxlength="8" data-testid="external-buyer" /></label>
    <template v-if="zeroRated">
      <label class="ppage__check"><input v-model="form.customs" type="checkbox" data-testid="external-customs" />經海關出口</label>
      <label class="field"><span class="field__label">零稅率原因（71 到 79）</span><input v-model="form.zero_tax_reason" type="text" inputmode="numeric" maxlength="2" data-testid="external-zero-reason" /></label>
    </template>
    <label class="ppage__check"><input v-model="form.voided" type="checkbox" data-testid="external-voided" />這張發票已經作廢</label>
    <p v-if="error" class="ppage__error" role="alert" data-testid="external-error">{{ error }}</p>
    <div class="ppage__actions">
      <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="external-submit">登錄發票</button>
      <button v-if="reminder" type="button" class="btn" data-testid="external-cancel" @click="emit('cancel')">取消</button>
    </div>
  </form>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-ext-form {
  display: grid;
  gap: 8px;
  max-width: 560px;
}
</style>
