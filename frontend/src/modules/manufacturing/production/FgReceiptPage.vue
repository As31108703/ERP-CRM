<script setup lang="ts">
import { ref } from "vue";
import { get } from "../../../api/client";
import type { DocOut } from "../../../api/types";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD } from "../../shared/production/docColumns";
import { INVOICE_NO_HINT, isInvoiceNo } from "../../shared/production/invoice";
import { fmtQty } from "../../shared/production/qty";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { FG_RECEIPTS, WORK_ORDERS, itemLabel } from "./mfgApi";

/**
 * 完工入庫：一張只入一個工單的主件（數量、工時、批號）。委外工單另填加工費（元，預設
 * round(數量 × 加工單價 ÷ 100)）、稅別與供應商發票；加工費也可以過帳後再補填。
 * 過帳後明細列出這張單自動扣的倒扣料。
 */
interface WorkOrderInfo { subcontract: boolean; unitPriceMinor: number | null; supplierName: string | null }

const wo = ref<WorkOrderInfo | null>(null);
const feeNet = ref("");
/** 使用者改過加工費後就不再依數量重算。 */
const feeTouched = ref(false);
const feeTaxType = ref("taxable");
const invoiceNo = ref("");
const invoiceDate = ref("");
let woSeq = 0;
/** 讀進來時的委外欄位，用來判斷有沒有未儲存的修改。 */
const savedFee = ref("");
const feeKey = (fee: string): string => JSON.stringify([fee.trim(), feeTaxType.value, invoiceNo.value.trim(), invoiceDate.value]);

/** 稅別的選項與名稱來自後端（`/erp/options` 的 `tax_types`）。 */
const { options } = useErpOptions();

async function loadWorkOrder(id: unknown): Promise<void> {
  const mine = ++woSeq;
  wo.value = null;
  if (typeof id !== "string" || !id) return;
  try {
    const d = await get<DocOut>(`${WORK_ORDERS}/${encodeURIComponent(id)}`);
    if (mine !== woSeq) return;
    wo.value = {
      subcontract: d.subcontract === true,
      unitPriceMinor: typeof d.subcontract_unit_price_minor === "number" ? d.subcontract_unit_price_minor : null,
      supplierName: typeof d.supplier_name === "string" ? d.supplier_name : null,
    };
  } catch {
    /* 讀不到工單時不顯示委外欄位 */
  }
}

/** 預設加工費（元）：round(數量 × 加工單價（分）÷ 100)；數量或單價不明時空白。 */
function defaultFee(qty: unknown): string {
  const q = Number(qty);
  const price = wo.value?.unitPriceMinor;
  if (typeof price !== "number" || !Number.isFinite(q) || q <= 0) return "";
  return String(Math.round((q * price) / 100));
}
const feeValue = (form: Record<string, unknown>): string => (feeTouched.value ? feeNet.value : defaultFee(form.qty));
function onFee(text: string): void {
  feeNet.value = text;
  feeTouched.value = true;
}

/** 加工費與發票欄位；格式不對回傳錯誤訊息。 */
function feeBody(fee: string): Record<string, unknown> | string {
  const out: Record<string, unknown> = {};
  const text = fee.trim();
  if (text !== "") {
    if (!/^\d+$/.test(text)) return "加工費請輸入 0 以上的整數（元，未稅）。";
    out.fee_net = Number(text);
    out.fee_tax_type = feeTaxType.value;
  }
  const no = invoiceNo.value.trim();
  if (no) {
    if (!isInvoiceNo(no)) return INVOICE_NO_HINT;
    out.supplier_invoice_no = no;
  }
  if (invoiceDate.value) out.supplier_invoice_date = invoiceDate.value;
  return out;
}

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
    feeTouched.value = typeof fee === "number";
    feeTaxType.value = typeof doc?.fee_tax_type === "string" ? doc.fee_tax_type : "taxable";
    invoiceNo.value = typeof doc?.supplier_invoice_no === "string" ? doc.supplier_invoice_no : "";
    invoiceDate.value = typeof doc?.supplier_invoice_date === "string" ? doc.supplier_invoice_date : "";
    savedFee.value = feeKey(feeNet.value);
    void loadWorkOrder(doc?.work_order_id);
  },
  // 委外工單的預設加工費也算未儲存：直接按「確認完工入庫」時先存進去
  extraDirty: (form) => wo.value?.subcontract === true && feeKey(feeValue(form)) !== savedFee.value,
  extraBody: (_creating, form) => (wo.value?.subcontract ? feeBody(feeValue(form)) : {}),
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
  const body = feeBody(feeNet.value);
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
      <section v-if="wo?.subcontract && (editable || (doc && typeof doc.fee_net === 'number'))" class="ppage__section" data-testid="fg-subcontract">
        <h2 class="ppage__section-title">委外加工費<template v-if="wo.supplierName">（{{ wo.supplierName }}）</template></h2>
        <form class="ppage__form" novalidate @submit.prevent>
          <label class="field">
            <span class="field__label">加工費（元，未稅）</span>
            <input :value="feeValue(form)" type="text" inputmode="numeric" :disabled="!editable" data-testid="fg-fee-net" @input="onFee(($event.target as HTMLInputElement).value)" />
            <span class="field__hint">預設是完工數量乘以工單的加工單價；可以改成供應商實際請款的金額，或留白之後再補。</span>
          </label>
          <label class="field">
            <span class="field__label">稅別</span>
            <select v-model="feeTaxType" :disabled="!editable" data-testid="fg-fee-tax-type">
              <option v-for="t in options.tax_types" :key="t.value" :value="t.value">{{ t.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">供應商發票號碼</span>
            <input v-model="invoiceNo" type="text" maxlength="10" :disabled="!editable" data-testid="fg-invoice-no" />
          </label>
          <label class="field">
            <span class="field__label">發票日期</span>
            <input v-model="invoiceDate" type="date" :disabled="!editable" data-testid="fg-invoice-date" />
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
