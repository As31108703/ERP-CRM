<script setup lang="ts">
import { ref } from "vue";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";
import { INVOICE_NO_HINT, isInvoiceNo } from "../../shared/production/invoice";
import LineItemExtras from "../../shared/production/LineItemExtras.vue";

const returnSpec = {
  key: "return",
  label: "開進貨退出",
  base: "/api/v1/purchasing/returns",
  path: "/erp/purchasing/returns",
  body: (d: { id: string }) => ({ source_kind: "pur_receipt", source_id: d.id, receipt_id: d.id }),
};

const cfg: DocConfig = {
  base: "/api/v1/purchasing/receipts",
  kind: "pur_receipt",
  title: "進貨單",
  path: "/erp/purchasing/receipts",
  writePermission: "purchasing:write",
  headerFields: [
    { key: "supplier_id", label: "供應商", type: "supplier", required: true },
    DATE_FIELD,
    { key: "price_includes_tax", label: "單價已含稅", type: "checkbox", sendIfChanged: true, hint: "不改的話，依對方的交易資料決定。" },
    { key: "order_discount", label: "整張折扣（元）", type: "number" },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, PRICE_COLUMN],
  priceField: "unit_price_minor",
  keepKeys: ["unit", "tax_type", "discount_pct", "source_line_id", "expiry_date", "description"],
  allowFraction: true,
  converts: (doc) => (doc.status === "posted" ? [returnSpec] : []),
  alternatives: { pur_return: returnSpec },
};

type Line = Record<string, unknown>;
const invoiceNo = ref("");
const invoiceDate = ref("");
const invoiceError = ref("");
async function saveInvoice(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  invoiceError.value = "";
  if (!isInvoiceNo(invoiceNo.value)) {
    invoiceError.value = INVOICE_NO_HINT;
    return;
  }
  if (!invoiceDate.value) {
    invoiceError.value = "請選發票日期。";
    return;
  }
  await run("set_supplier_invoice", { invoice_no: invoiceNo.value.trim(), invoice_date: invoiceDate.value });
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="貨到了登記進貨。過帳後庫存才會增加；供應商發票可以事後補填。">
    <template #after-lines="{ lines, setLine, editable, form }">
      <LineItemExtras :lines="(lines as Line[])" :set-line="setLine" :editable="editable" units expiry :base-date="(form.doc_date as string) || ''" />
    </template>
    <template #actions="{ doc, run, busy, canWrite }">
      <form v-if="canWrite && doc && doc.status === 'posted'" class="ppage__form" novalidate data-testid="supplier-invoice" @submit.prevent="saveInvoice(run)">
        <p class="ppage__meta">供應商發票：{{ doc.supplier_invoice_no ?? "尚未補填" }}</p>
        <label class="field"><span class="field__label">發票號碼</span><input v-model="invoiceNo" type="text" maxlength="10" data-testid="invoice-no" /></label>
        <label class="field"><span class="field__label">發票日期</span><input v-model="invoiceDate" type="date" data-testid="invoice-date" /></label>
        <p v-if="invoiceError" class="ppage__error" role="alert">{{ invoiceError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="invoice-save">補填供應商發票</button>
      </form>
    </template>
  </DocWorkbench>
</template>
