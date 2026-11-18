<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { EinvReminder } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import type { ErpOptions } from "../../shared/production/useErpOptions";
import { EINV_API, wholeYuan, yuan } from "./api";

/**
 * 單張登錄外部發票（§5.7）：在本系統以外開立的電子發票，例如到 momo 加值中心開給 momo 的點數發票。
 * 發票種類、稅別、零稅率原因與通關方式的選項與名稱都來自後端（`/erp/options` 的 `einvoice_external_kinds`、
 * `tax_types`、`einvoice_zero_tax_reasons`、`einvoice_customs_marks`）。從平台提醒打開時預填金額、送出帶 `reminder_id`。
 * 金額是整數元；號碼、統編、金額的檢查由後端回覆，訊息照登。
 * 選項由頁面讀一次後傳入（`options`）；同一頁有兩張表單時以 `testid` 區分測試代號（預設 `external`）。
 */
const props = withDefaults(defineProps<{ options: ErpOptions; reminder?: EinvReminder | null; testid?: string }>(), { reminder: null, testid: "external" });
const emit = defineEmits<{ done: [message: string]; cancel: [] }>();
const store = useWorkspaceStore();
const options = computed(() => props.options);

function blank() {
  return { invoice_no: "", invoice_date: "", external_kind: "", tax_type: "", total: "", net: "", tax: "", buyer_tax_id: "", voided: false, customs_mark: "", zero_tax_reason: "" };
}
const form = ref(blank());
const error = ref("");

const taxTypes = computed(() => options.value.tax_types);
const kinds = computed(() => options.value.einvoice_external_kinds);
/** 選項讀到後補上預設（後端清單的第一個）。 */
function fillDefaults(): void {
  if (!form.value.tax_type && taxTypes.value.length) form.value.tax_type = taxTypes.value[0].value;
  if (!form.value.external_kind && kinds.value.length) form.value.external_kind = kinds.value[0].value;
}
watch([taxTypes, kinds], fillDefaults, { immediate: true });
watch(
  () => props.reminder,
  (r) => {
    form.value = { ...blank(), total: r ? String(r.amount) : "" };
    fillDefaults();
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
  if (!f.external_kind) {
    error.value = "請選擇發票種類。";
    return;
  }
  const body: Record<string, unknown> = { invoice_no: f.invoice_no.trim(), invoice_date: f.invoice_date, external_kind: f.external_kind, tax_type: f.tax_type, total };
  if (net !== null) body.net = net;
  if (tax !== null) body.tax = tax;
  if (f.buyer_tax_id.trim()) body.buyer_tax_id = f.buyer_tax_id.trim();
  if (f.voided) body.voided = true;
  if (zeroRated.value) {
    if (f.customs_mark) body.customs_clearance_mark = f.customs_mark;
    if (f.zero_tax_reason) body.zero_tax_reason = f.zero_tax_reason;
  }
  if (props.reminder) body.reminder_id = props.reminder.id;
  const res = await store.run("POST", EINV_API.external, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  const number = String(body.invoice_no);
  form.value = blank();
  fillDefaults();
  emit("done", `已登錄發票 ${number}。`);
}
</script>

<template>
  <form class="einv-ext-form" novalidate :data-testid="`${testid}-form`" @submit.prevent="submit">
    <p v-if="reminder" class="erp-void" role="status" :data-testid="`${testid}-form-reminder`">{{ reminder.text }}（{{ yuan(reminder.amount) }} 元）</p>
    <label class="field"><span class="field__label">發票號碼</span><input v-model="form.invoice_no" type="text" maxlength="20" autocomplete="off" placeholder="AB12345678" :data-testid="`${testid}-no`" /></label>
    <label class="field"><span class="field__label">發票日期</span><input v-model="form.invoice_date" type="date" :data-testid="`${testid}-date`" /></label>
    <label v-if="kinds.length" class="field">
      <span class="field__label">發票種類</span>
      <select v-model="form.external_kind" :data-testid="`${testid}-kind`">
        <option v-for="k in kinds" :key="k.value" :value="k.value">{{ k.label }}</option>
      </select>
    </label>
    <label v-if="taxTypes.length" class="field">
      <span class="field__label">稅別</span>
      <select v-model="form.tax_type" :data-testid="`${testid}-tax-type`">
        <option v-for="t in taxTypes" :key="t.value" :value="t.value">{{ t.label }}</option>
      </select>
    </label>
    <label class="field"><span class="field__label">含稅金額（元）</span><input v-model="form.total" type="text" inputmode="numeric" :data-testid="`${testid}-total`" /></label>
    <label class="field"><span class="field__label">未稅金額（元，可不填，系統會從含稅金額拆）</span><input v-model="form.net" type="text" inputmode="numeric" :data-testid="`${testid}-net`" /></label>
    <label class="field"><span class="field__label">稅額（元，可不填）</span><input v-model="form.tax" type="text" inputmode="numeric" :data-testid="`${testid}-tax`" /></label>
    <label class="field"><span class="field__label">買方統編（開給公司時填）</span><input v-model="form.buyer_tax_id" type="text" inputmode="numeric" maxlength="8" :data-testid="`${testid}-buyer`" /></label>
    <template v-if="zeroRated">
      <label class="field">
        <span class="field__label">零稅率原因</span>
        <select v-model="form.zero_tax_reason" :data-testid="`${testid}-zero-reason`">
          <option value="">（請選擇）</option>
          <option v-for="o in options.einvoice_zero_tax_reasons" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
      <label class="field">
        <span class="field__label">通關方式</span>
        <select v-model="form.customs_mark" :data-testid="`${testid}-customs`">
          <option value="">（不填）</option>
          <option v-for="o in options.einvoice_customs_marks" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
    </template>
    <label class="ppage__check"><input v-model="form.voided" type="checkbox" :data-testid="`${testid}-voided`" />這張發票已經作廢</label>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`${testid}-error`">{{ error }}</p>
    <div class="ppage__actions">
      <button type="submit" class="btn btn--primary" :disabled="store.busy" :data-testid="`${testid}-submit`">登錄發票</button>
      <button v-if="reminder" type="button" class="btn" :data-testid="`${testid}-cancel`" @click="emit('cancel')">取消</button>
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
