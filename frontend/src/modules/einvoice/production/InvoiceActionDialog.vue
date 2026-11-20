<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ApiError } from "../../../api/client";
import type { EinvAllowance, EinvDetail } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import Dialog from "../../../ui/Dialog.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { consumerBody, consumerProblem, EINV_API, emptyConsumer, wholeYuan, yuan } from "./api";
import ConsumerOptions from "./ConsumerOptions.vue";

/**
 * 發票明細的動作對話框。要不要顯示、第一句說明一律照後端的 `actions`（`explanation`）；
 * 錯誤照登後端訊息（`erpErrorMessage`）。作廢、註銷重開、折讓與折讓作廢的原因必填；
 * B2B 發票作廢或註銷重開時多一個「我已聯絡買方」，沒勾不能送出。
 * 作廢在跨期時（`actions.void.mode = "allowance"`）改開全額折讓單：送 `POST …/allowances {reason, full: true}`，
 * 明細由後端依剩餘可折讓額組成（SP4 Task 13），標題與完成訊息也改成「開立全額折讓單」。
 * 折讓金額只收整數元（後端以元為單位）。
 * 作廢系統自動開立的折讓單（銷貨退回產生）時，後端在折讓單帶 `void_warning`（作廢不會調整庫存與銷貨）：
 * 照登這句提醒（下一步也寫在後端這一句裡，前端不另寫），多一個「我了解上面的提醒」的勾選，沒勾不能送出；勾選後送 `acknowledge_warning: true`（後端也要求，
 * 沒帶時 409 `allowance_void_warning`，訊息照登）。
 * 送出失敗是 409／412（發票剛被改過）時通知頁面重新讀取（`stale`），對話框與錯誤訊息留著，再送一次就用新的版本號。
 */
export type ActionKind = "void" | "cancel" | "allowance" | "fix" | "issue_draft" | "allowance_void" | "resolve_issue" | "resolve_void";

const props = defineProps<{ open: boolean; kind: ActionKind | null; invoice: EinvDetail; allowance?: EinvAllowance | null }>();
const emit = defineEmits<{ close: []; done: [message: string]; stale: [] }>();
const store = useWorkspaceStore();
/** 選項只有註銷重開與修正（載具類別）要用：打開那兩種對話框時才讀，讀到後就沿用（讀失敗下次打開再讀）。 */
const { options, loaded: optionsLoaded, failed: optionsFailed, reload: loadOptions } = useErpOptions({ immediate: false });

const TITLES: Record<ActionKind, string> = {
  void: "作廢發票",
  cancel: "註銷重開",
  allowance: "開折讓單",
  fix: "修正發票",
  issue_draft: "確認開立",
  allowance_void: "作廢折讓單",
  resolve_issue: "確認折讓單是否已開立",
  resolve_void: "確認折讓單是否已作廢",
};
const FULL_ALLOWANCE = "開立全額折讓單";

const reason = ref("");
const contacted = ref(false);
const buyer = ref({ buyer_tax_id: "", buyer_name: "", buyer_email: "", buyer_address: "", remark: "" });
const consumer = ref(emptyConsumer());
type AllowanceRow = { line: number; amount: string };
const rows = ref<AllowanceRow[]>([]);
const outcome = ref("");
const providerNo = ref("");
const day = ref("");
const error = ref("");

const inv = computed(() => props.invoice);
const isB2b = computed(() => inv.value.kind === "b2b");
/** 作廢改開全額折讓單（跨期）：明細由後端組。 */
const fullAllowance = computed(() => props.kind === "void" && inv.value.actions.void.mode === "allowance");
const title = computed(() => (fullAllowance.value ? FULL_ALLOWANCE : props.kind ? TITLES[props.kind] : ""));
const needsLines = computed(() => props.kind === "allowance");
/** 剩餘可折讓額的一句話（金額口徑：有統編是未稅、沒有統編是含稅）。 */
const remainingText = computed(() => `這張發票還能折讓 ${yuan(inv.value.actions.allowance.remaining)} 元${isB2b.value ? "（未稅）" : "（含稅）"}。`);
const needsReason = computed(() => props.kind !== "fix" && props.kind !== "issue_draft");
/** 作廢自動開立的折讓單：後端的提醒（沒有就是 null）。 */
const voidWarning = computed(() => (props.kind === "allowance_void" ? (props.allowance?.void_warning ?? null) : null));
const acknowledged = ref(false);
const needsContact = computed(() => isB2b.value && ((props.kind === "void" && inv.value.actions.void.mode === "void") || props.kind === "cancel"));

const explanation = computed(() => {
  const a = inv.value.actions;
  if (props.kind === "void") return a.void.explanation;
  if (props.kind === "cancel") return a.cancel_reissue.explanation;
  if (props.kind === "allowance") return `${remainingText.value}${isB2b.value ? "有統編的發票請填未稅金額。" : "請填含稅金額。"}`;
  if (props.kind === "fix") return inv.value.last_error?.message ?? "修改下面的欄位後重新送出；都不改就是原樣重新送出。";
  if (props.kind === "issue_draft") return "確認買方資料後開立這張彙總發票。";
  if (props.kind === "allowance_void") return `折讓單 ${props.allowance?.allowance_number ?? ""} 會作廢，作廢後不能復原。`;
  if (props.kind === "resolve_issue") return props.allowance?.last_error?.message ?? "這張折讓單送出後沒有確定結果，請到加值中心的廠商後台確認後選擇。";
  if (props.kind === "resolve_void") return props.allowance?.last_error?.message ?? "這張折讓單的作廢沒有確定結果，請到加值中心的廠商後台確認後選擇。";
  return null;
});

watch(
  () => [props.open, props.kind] as const,
  ([open]) => {
    if (!open) return;
    if ((props.kind === "cancel" || props.kind === "fix") && (!optionsLoaded.value || optionsFailed.value)) void loadOptions();
    reason.value = "";
    contacted.value = false;
    acknowledged.value = false;
    error.value = "";
    outcome.value = "";
    providerNo.value = "";
    day.value = "";
    consumer.value = emptyConsumer();
    buyer.value = {
      buyer_tax_id: props.kind === "issue_draft" ? (inv.value.buyer_tax_id ?? "") : "",
      buyer_name: props.kind === "issue_draft" ? (inv.value.buyer_name ?? "") : "",
      buyer_email: "",
      buyer_address: "",
      remark: props.kind === "issue_draft" ? (inv.value.remark ?? "") : "",
    };
    rows.value = [{ line: inv.value.lines[0]?.seq ?? 0, amount: "" }];
  },
  { immediate: true },
);

const canSubmit = computed(() => {
  if (store.busy) return false;
  if (needsReason.value && !reason.value.trim()) return false;
  if (needsContact.value && !contacted.value) return false;
  if (voidWarning.value && !acknowledged.value) return false;
  if ((props.kind === "resolve_issue" || props.kind === "resolve_void") && !outcome.value) return false;
  return true;
});

/** 只放有填的欄位（空白不送，避免把原本的資料清掉）。 */
function filled(keys: (keyof typeof buyer.value)[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const k of keys) if (buyer.value[k].trim()) out[k] = buyer.value[k].trim();
  return out;
}

function allowanceLines(): { description: string; qty: string; unit_price_minor: number; tax_type: string }[] | string {
  const out = [];
  for (const [i, r] of rows.value.entries()) {
    if (!r.amount.trim()) continue;
    const line = inv.value.lines.find((l) => l.seq === r.line);
    const whole = wholeYuan(r.amount);
    if (!line) return `第 ${i + 1} 列請選擇要折讓的品項。`;
    if (whole === null || whole <= 0) return `第 ${i + 1} 列的金額請填大於 0 的整數元。`;
    out.push({ description: line.description, qty: "1", unit_price_minor: whole * 100, tax_type: line.tax_type });
  }
  return out.length ? out : "請至少填一列折讓金額。";
}

function request(): { method: "POST" | "PATCH"; path: string; body: Record<string, unknown>; version: number } | string {
  const id = inv.value.id;
  const version = inv.value.row_version;
  const why = reason.value.trim();
  const a = props.allowance;
  switch (props.kind) {
    case "void": {
      if (fullAllowance.value) return { method: "POST", path: EINV_API.invoiceVerb(id, "allowances"), body: { reason: why, full: true }, version };
      return { method: "POST", path: EINV_API.invoiceVerb(id, "void"), body: { reason: why, ...(isB2b.value ? { buyer_contacted: contacted.value } : {}) }, version };
    }
    case "cancel": {
      const problem = consumerProblem(consumer.value, options.value.einvoice_carrier_types);
      if (problem) return problem;
      const corrections = { ...filled(["buyer_tax_id", "buyer_name", "buyer_email", "buyer_address"]), ...consumerBody(consumer.value) };
      return { method: "POST", path: EINV_API.invoiceVerb(id, "cancel-reissue"), body: { reason: why, corrections, ...(isB2b.value ? { buyer_contacted: contacted.value } : {}) }, version };
    }
    case "allowance": {
      const lines = allowanceLines();
      if (typeof lines === "string") return lines;
      return { method: "POST", path: EINV_API.invoiceVerb(id, "allowances"), body: { reason: why, lines }, version };
    }
    case "fix": {
      const problem = consumerProblem(consumer.value, options.value.einvoice_carrier_types);
      if (problem) return problem;
      return { method: "PATCH", path: EINV_API.invoice(id), body: { ...filled(["buyer_tax_id", "buyer_name", "buyer_email", "buyer_address"]), ...consumerBody(consumer.value) }, version };
    }
    case "issue_draft":
      return { method: "POST", path: EINV_API.invoiceVerb(id, "issue-draft"), body: filled(["buyer_tax_id", "buyer_name", "buyer_email", "buyer_address", "remark"]), version };
    case "allowance_void":
      if (!a) return "找不到這張折讓單。";
      return { method: "POST", path: EINV_API.allowanceVerb(a.id, "void"), body: { reason: why, ...(voidWarning.value ? { acknowledge_warning: acknowledged.value } : {}) }, version: a.row_version };
    case "resolve_issue": {
      if (!a) return "找不到這張折讓單。";
      const body: Record<string, unknown> = { outcome: outcome.value, reason: why };
      if (outcome.value === "issued") Object.assign(body, { provider_allowance_no: providerNo.value.trim(), issued_on: day.value });
      return { method: "POST", path: EINV_API.allowanceVerb(a.id, "resolve"), body, version: a.row_version };
    }
    case "resolve_void": {
      if (!a) return "找不到這張折讓單。";
      const body: Record<string, unknown> = { outcome: outcome.value, reason: why };
      if (outcome.value === "voided") body.voided_on = day.value;
      return { method: "POST", path: EINV_API.allowanceVerb(a.id, "resolve-void"), body, version: a.row_version };
    }
    default:
      return "不認得的動作。";
  }
}

async function submit(): Promise<void> {
  if (!canSubmit.value || !props.kind) return;
  error.value = "";
  const req = request();
  if (typeof req === "string") {
    error.value = req;
    return;
  }
  const res = await store.run(req.method, req.path, req.body, { recordVersion: req.version, localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (err instanceof ApiError && (err.status === 409 || err.status === 412)) emit("stale");
    return;
  }
  emit("done", `已送出：${title.value}。`);
}
</script>

<template>
  <Dialog :open="open && kind !== null" :title="title" :wide="needsLines" @close="emit('close')">
    <form v-if="kind" class="einv-dialog" novalidate data-testid="einv-dialog" @submit.prevent="submit">
      <p v-if="explanation" class="einv-dialog__lead" data-testid="einv-dialog-explanation">{{ explanation }}</p>

      <p v-if="voidWarning" class="erp-void" role="alert" data-testid="einv-dialog-void-warning">{{ voidWarning }}</p>

      <p v-if="fullAllowance" class="ppage__meta" data-testid="einv-dialog-remaining">{{ remainingText }}會全部折讓，明細由系統依發票內容組成。</p>

      <fieldset v-if="needsLines" class="einv-dialog__rows" data-testid="einv-allowance-rows">
        <legend>折讓明細</legend>
        <div v-for="(r, i) in rows" :key="i" class="einv-dialog__row">
          <label class="field">
            <span class="field__label">品項</span>
            <select v-model.number="r.line" :data-testid="`einv-allowance-line-${i}`">
              <option v-for="l in invoice.lines" :key="l.seq" :value="l.seq">{{ l.description }}（{{ l.tax_type_label }}）</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">金額（整數元）</span>
            <input v-model="r.amount" type="text" inputmode="numeric" :data-testid="`einv-allowance-amount-${i}`" />
          </label>
        </div>
        <button type="button" class="btn btn--sm" data-testid="einv-allowance-add" @click="rows.push({ line: invoice.lines[0]?.seq ?? 0, amount: '' })">再加一列</button>
      </fieldset>

      <template v-if="kind === 'cancel' || kind === 'fix' || kind === 'issue_draft'">
        <p v-if="kind === 'cancel'" class="ppage__meta">只填要更正的欄位，沒填的照原發票。</p>
        <label class="field"><span class="field__label">買方統編</span><input v-model="buyer.buyer_tax_id" type="text" inputmode="numeric" maxlength="8" data-testid="einv-dialog-tax-id" /></label>
        <label class="field"><span class="field__label">買方名稱</span><input v-model="buyer.buyer_name" type="text" maxlength="200" data-testid="einv-dialog-name" /></label>
        <label class="field"><span class="field__label">買方 Email</span><input v-model="buyer.buyer_email" type="email" maxlength="200" data-testid="einv-dialog-email" /></label>
        <label class="field"><span class="field__label">買方地址</span><input v-model="buyer.buyer_address" type="text" maxlength="200" data-testid="einv-dialog-address" /></label>
        <label v-if="kind === 'issue_draft'" class="field"><span class="field__label">備註</span><input v-model="buyer.remark" type="text" maxlength="200" data-testid="einv-dialog-remark" /></label>
        <ConsumerOptions v-if="kind !== 'issue_draft'" v-model="consumer" :types="options.einvoice_carrier_types" :paper="false" testid="einv-dialog-consumer" />
      </template>

      <fieldset v-if="kind === 'resolve_issue' || kind === 'resolve_void'" class="ppage__checks">
        <legend>到加值中心的廠商後台確認後選擇</legend>
        <label class="ppage__check"><input v-model="outcome" type="radio" :value="kind === 'resolve_issue' ? 'issued' : 'voided'" data-testid="einv-outcome-yes" />{{ kind === "resolve_issue" ? "加值中心已經開出這張折讓單" : "加值中心已經作廢這張折讓單" }}</label>
        <label class="ppage__check"><input v-model="outcome" type="radio" :value="kind === 'resolve_issue' ? 'not_issued' : 'not_voided'" data-testid="einv-outcome-no" />{{ kind === "resolve_issue" ? "加值中心沒有開出" : "加值中心沒有作廢" }}</label>
      </fieldset>
      <template v-if="outcome === 'issued'">
        <label class="field"><span class="field__label">加值中心的折讓單號</span><input v-model="providerNo" type="text" maxlength="40" data-testid="einv-provider-no" /></label>
        <label class="field"><span class="field__label">折讓日期</span><input v-model="day" type="date" data-testid="einv-day" /></label>
      </template>
      <label v-if="outcome === 'voided'" class="field"><span class="field__label">作廢日期</span><input v-model="day" type="date" data-testid="einv-day" /></label>

      <label v-if="needsReason" class="field">
        <span class="field__label">原因（必填）</span>
        <textarea v-model="reason" rows="2" maxlength="200" required data-testid="einv-dialog-reason"></textarea>
      </label>
      <label v-if="needsContact" class="ppage__check einv-dialog__contact">
        <input v-model="contacted" type="checkbox" data-testid="einv-dialog-contacted" />
        我已聯絡買方
      </label>
      <label v-if="voidWarning" class="ppage__check einv-dialog__contact">
        <input v-model="acknowledged" type="checkbox" data-testid="einv-dialog-void-ack" />
        我了解上面的提醒
      </label>
      <p v-if="error" class="ppage__error" role="alert" data-testid="einv-dialog-error">{{ error }}</p>
    </form>
    <template #footer>
      <button type="button" class="btn" @click="emit('close')">取消</button>
      <button type="button" class="btn btn--primary" :disabled="!canSubmit" data-testid="einv-dialog-submit" @click="submit">送出</button>
    </template>
  </Dialog>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-dialog {
  display: grid;
  gap: 12px;
}
.einv-dialog__lead {
  margin: 0;
  font-weight: 600;
}
.einv-dialog__rows {
  display: grid;
  gap: 8px;
  margin: 0;
  padding: 8px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.einv-dialog__row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.einv-dialog__row .field {
  flex: 1 1 180px;
}
.einv-dialog__contact {
  font-weight: 600;
}
</style>
