<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { get } from "../../../api/client";
import type { DocOut } from "../../../api/types";
import { usePermissions } from "../../company/production";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD } from "../../shared/production/docColumns";
import { erpErrorMessage } from "../../shared/production/errors";
import { INVOICE_NO_HINT, isInvoiceNo } from "../../shared/production/invoice";
import { fmtQty } from "../../shared/production/qty";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { FG_RECEIPTS, WORK_ORDERS, itemLabel } from "./mfgApi";

/**
 * 完工入庫：一張只入一個工單的主件（數量、工時、批號）。委外工單另填加工費（元，未稅）、稅別與
 * 供應商發票；加工費也可以過帳後再補填。過帳後明細列出這張單自動扣的倒扣料。
 *
 * 加工費是應付帳款的來源，後端要求 `purchasing:write`：沒有採購寫入權限的人看不到可編輯的
 * 加工費欄位，儲存時也不送任何加工費欄位（過帳後由有權限的人補填）。有權限時，只有使用者動過
 * 加工費區塊才送出這些欄位；清空的欄位送 null（清除草稿上已存的值）。預設金額
 * round(數量 × 加工單價 ÷ 100) 只顯示為建議，按「帶入預設」才會填進欄位。
 */
interface WorkOrderInfo { subcontract: boolean; unitPriceMinor: number | null; supplierName: string | null }

const wo = ref<WorkOrderInfo | null>(null);
const feeNet = ref("");
/** 使用者動過加工費區塊（金額、稅別、發票）；沒動過時儲存不送這些欄位。 */
const feeEdited = ref(false);
const { can } = usePermissions();
/** 可以填加工費（等同可以執行 `fg_receipt.set_subcontract_fee`）。 */
const canWriteFee = computed(() => can("purchasing:write"));
/** 稅別：單據上已存的值；沒有時用後端選項的第一個（後端沒收到稅別時也有自己的預設）。 */
const feeTaxType = ref("");
const invoiceNo = ref("");
const invoiceDate = ref("");
let woSeq = 0;
/** 讀進來時的委外欄位，用來判斷有沒有未儲存的修改。 */
const savedFee = ref("");
const feeKey = (fee: string): string => JSON.stringify([fee.trim(), feeTaxType.value, invoiceNo.value.trim(), invoiceDate.value]);

/** 稅別的選項與名稱來自後端（`/erp/options` 的 `tax_types`）。 */
const { options } = useErpOptions();
const taxDefault = (): string => options.value.tax_types[0]?.value ?? "";
watch(
  () => options.value.tax_types,
  () => {
    if (!feeTaxType.value) feeTaxType.value = taxDefault();
  },
);
/** 讀不到工單時的說明（委外加工費要看工單才知道要不要填）。 */
const woError = ref("");

async function loadWorkOrder(id: unknown): Promise<void> {
  const mine = ++woSeq;
  wo.value = null;
  woError.value = "";
  if (typeof id !== "string" || !id) return;
  try {
    const d = await get<DocOut>(`${WORK_ORDERS}/${encodeURIComponent(id)}`);
    if (mine !== woSeq) return;
    wo.value = {
      subcontract: d.subcontract === true,
      unitPriceMinor: typeof d.subcontract_unit_price_minor === "number" ? d.subcontract_unit_price_minor : null,
      supplierName: typeof d.supplier_name === "string" ? d.supplier_name : null,
    };
  } catch (err) {
    if (mine === woSeq) woError.value = `讀不到這張單的工單，委外加工費暫時無法顯示：${erpErrorMessage(err)}`;
  }
}

/** 建議的加工費（元）：round(數量 × 加工單價（分）÷ 100)；數量或單價不明時空白。 */
function defaultFee(qty: unknown): string {
  const q = Number(qty);
  const price = wo.value?.unitPriceMinor;
  if (typeof price !== "number" || !Number.isFinite(q) || q <= 0) return "";
  return String(Math.round((q * price) / 100));
}
function markFeeEdited(): void {
  feeEdited.value = true;
}
function onFee(text: string): void {
  feeNet.value = text;
  markFeeEdited();
}
function useDefaultFee(form: Record<string, unknown>): void {
  onFee(defaultFee(form.qty));
}

/**
 * 加工費與發票欄位；格式不對回傳錯誤訊息。`clearEmpty` 時空白欄位送 null（清除已存的值），
 * 否則省略（過帳後補填只送有填的欄位）。
 */
function feeBody(fee: string, clearEmpty: boolean): Record<string, unknown> | string {
  const out: Record<string, unknown> = {};
  const text = fee.trim();
  if (text !== "") {
    if (!/^\d+$/.test(text)) return "加工費請輸入 0 以上的整數（元，未稅）。";
    out.fee_net = Number(text);
    if (feeTaxType.value) out.fee_tax_type = feeTaxType.value;
  } else if (clearEmpty) out.fee_net = null;
  const no = invoiceNo.value.trim();
  if (no) {
    if (!isInvoiceNo(no)) return INVOICE_NO_HINT;
    out.supplier_invoice_no = no;
  } else if (clearEmpty) out.supplier_invoice_no = null;
  if (invoiceDate.value) out.supplier_invoice_date = invoiceDate.value;
  else if (clearEmpty) out.supplier_invoice_date = null;
  return out;
}
/** 儲存時要送加工費欄位：委外工單、有權限、使用者動過，而且和讀進來時不同。 */
const sendFee = (): boolean => wo.value?.subcontract === true && canWriteFee.value && feeEdited.value && feeKey(feeNet.value) !== savedFee.value;

const cfg: DocConfig = {
  base: FG_RECEIPTS,
  kind: "mfg_fg_receipt",
  title: "完工入庫單",
  path: "/erp/manufacturing/fg-receipts",
  writePermission: "manufacturing:write",
  headerFields: [
    DATE_FIELD,
    { key: "qty", label: "完工數量", type: "qty", required: true },
    { key: "labor_hours", label: "工時（小時）", type: "text", hint: "成本結算依工時分攤工費，最多兩位小數。" },
    { key: "warehouse_id", label: "入庫倉", type: "warehouse", emptyLabel: "（依工單）" },
    { key: "lot_no", label: "批號", type: "text", visibleIf: ({ hasLotItems }) => hasLotItems },
    { key: "expiry_date", label: "有效日期", type: "date", visibleIf: ({ hasLotItems }) => hasLotItems },
    NOTES_FIELD,
  ],
  columns: [],
  lines: "custom",
  noCreate: true,
  pageVerbs: ["set_subcontract_fee"],
  onLoad: (doc) => {
    const fee = doc?.fee_net;
    feeNet.value = typeof fee === "number" ? String(fee) : "";
    feeEdited.value = false;
    feeTaxType.value = typeof doc?.fee_tax_type === "string" ? doc.fee_tax_type : taxDefault();
    invoiceNo.value = typeof doc?.supplier_invoice_no === "string" ? doc.supplier_invoice_no : "";
    invoiceDate.value = typeof doc?.supplier_invoice_date === "string" ? doc.supplier_invoice_date : "";
    savedFee.value = feeKey(feeNet.value);
    void loadWorkOrder(doc?.work_order_id);
  },
  // 動過的加工費算未儲存：直接按「確認完工入庫」時先存進去
  extraDirty: () => sendFee(),
  extraBody: () => (sendFee() ? feeBody(feeNet.value, true) : {}),
};

type Backflushed = { item_id?: string; code?: string; name?: string; qty?: string; unit?: string; lot_no?: string | null };
const backflushed = (doc: DocOut): Backflushed[] => (doc.lines ?? []) as Backflushed[];

const feeError = ref("");
async function saveFeeLater(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  feeError.value = "";
  if (!feeNet.value.trim()) {
    feeError.value = "請填寫加工費（元，未稅）。";
    return;
  }
  const body = feeBody(feeNet.value, false);
  if (typeof body === "string") {
    feeError.value = body;
    return;
  }
  await run("set_subcontract_fee", body);
}
const canFillLater = (doc: DocOut): boolean => Array.isArray(doc.secondary_actions) && doc.secondary_actions.some((a) => a.verb === "set_subcontract_fee");
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="做好的成品或半成品入庫。請從工單按「完工入庫」建立；確認後，勾選倒扣料的材料會自動扣庫存。">
    <template #lines="{ doc, form, editable }">
      <p v-if="woError" class="ppage__error" role="alert" data-testid="fg-wo-error">{{ woError }}</p>
      <section v-if="wo?.subcontract && editable && !canWriteFee" class="ppage__section" data-testid="fg-fee-no-permission">
        <h2 class="ppage__section-title">委外加工費<template v-if="wo.supplierName">（{{ wo.supplierName }}）</template></h2>
        <p class="ppage__meta">委外加工費要由有採購權限的同事填寫；這張單先完工入庫，過帳後再請他們補填。</p>
      </section>
      <section v-if="wo?.subcontract && ((editable && canWriteFee) || (doc && typeof doc.fee_net === 'number'))" class="ppage__section" data-testid="fg-subcontract">
        <h2 class="ppage__section-title">委外加工費<template v-if="wo.supplierName">（{{ wo.supplierName }}）</template></h2>
        <form class="ppage__form" novalidate @submit.prevent>
          <label class="field">
            <span class="field__label">加工費（元，未稅）</span>
            <input :value="feeNet" type="text" inputmode="numeric" :placeholder="defaultFee(form.qty)" :disabled="!editable || !canWriteFee" data-testid="fg-fee-net" @input="onFee(($event.target as HTMLInputElement).value)" />
            <span class="field__hint">
              填供應商實際請款的金額，或留白之後再補。
              <template v-if="editable && canWriteFee && defaultFee(form.qty)">
                依完工數量乘以工單的加工單價約 {{ defaultFee(form.qty) }} 元。
                <button type="button" class="btn btn--ghost btn--sm" data-testid="fg-fee-default" @click="useDefaultFee(form)">帶入 {{ defaultFee(form.qty) }} 元</button>
              </template>
            </span>
          </label>
          <label class="field">
            <span class="field__label">稅別</span>
            <select v-model="feeTaxType" :disabled="!editable || !canWriteFee" data-testid="fg-fee-tax-type" @change="markFeeEdited">
              <option v-for="t in options.tax_types" :key="t.value" :value="t.value">{{ t.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">供應商發票號碼</span>
            <input v-model="invoiceNo" type="text" maxlength="10" :disabled="!editable || !canWriteFee" data-testid="fg-invoice-no" @input="markFeeEdited" />
          </label>
          <label class="field">
            <span class="field__label">發票日期</span>
            <input v-model="invoiceDate" type="date" :disabled="!editable || !canWriteFee" data-testid="fg-invoice-date" @input="markFeeEdited" />
          </label>
        </form>
        <p v-if="doc && typeof doc.fee_total === 'number'" class="ppage__meta" data-testid="fg-fee-total">
          稅額 {{ doc.fee_tax }} 元　合計 {{ doc.fee_total }} 元
        </p>
      </section>
      <section v-if="doc && doc.status !== 'draft' && backflushed(doc).length" class="ppage__section">
        <h2 class="ppage__section-title">本單倒扣的材料</h2>
        <table class="erp-lines" data-testid="fg-backflush">
          <thead>
            <tr>
              <th>材料</th>
              <th>數量</th>
              <th>批號</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(l, i) in backflushed(doc)" :key="`${l.item_id}-${i}`">
              <td>{{ itemLabel(l.code, l.name) }}</td>
              <td class="num">{{ fmtQty(String(l.qty ?? "")) }} {{ l.unit ?? "" }}</td>
              <td>{{ l.lot_no ?? "" }}</td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>
    <template #actions="{ doc, run, busy }">
      <form v-if="doc && wo?.subcontract && canFillLater(doc)" class="ppage__form" novalidate data-testid="fg-fee-later" @submit.prevent="saveFeeLater(run)">
        <p class="ppage__meta">委外加工費尚未填寫。</p>
        <label class="field"><span class="field__label">加工費（元，未稅）</span><input v-model="feeNet" type="text" inputmode="numeric" data-testid="fg-fee-later-net" /></label>
        <label class="field">
          <span class="field__label">稅別</span>
          <select v-model="feeTaxType" data-testid="fg-fee-later-tax-type">
            <option v-for="t in options.tax_types" :key="t.value" :value="t.value">{{ t.label }}</option>
          </select>
        </label>
        <label class="field"><span class="field__label">供應商發票號碼</span><input v-model="invoiceNo" type="text" maxlength="10" data-testid="fg-fee-later-invoice-no" /></label>
        <label class="field"><span class="field__label">發票日期</span><input v-model="invoiceDate" type="date" data-testid="fg-fee-later-invoice-date" /></label>
        <p v-if="feeError" class="ppage__error" role="alert">{{ feeError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="fg-fee-later-save">{{ doc.secondary_actions!.find((a) => a.verb === "set_subcontract_fee")!.label }}</button>
      </form>
    </template>
  </DocWorkbench>
</template>
