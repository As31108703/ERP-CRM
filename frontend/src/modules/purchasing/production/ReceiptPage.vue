<script setup lang="ts">
import { ref } from "vue";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";
import { fmtQty } from "../../shared/production/qty";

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
    { key: "price_includes_tax", label: "單價已含稅", type: "checkbox" },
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
const factor = (l: Line): number => Number((l.raw as Line | undefined)?.purchase_factor ?? 1);
const raw = (l: Line, k: string): string => String((l.raw as Line | undefined)?.[k] ?? "");

/** 換算成庫存單位的數量；輸入單位是庫存單位時就是原數量。 */
function stockQty(l: Line): string {
  const q = Number(l.qty);
  if (!Number.isFinite(q)) return "";
  const n = l.unit === "purchase" ? q * factor(l) : q;
  return fmtQty((Math.round(n * 10000) / 10000).toString());
}

const invoiceNo = ref("");
const invoiceDate = ref("");
const invoiceError = ref("");
async function saveInvoice(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  invoiceError.value = "";
  if (!/^[A-Z]{2}\d{8}$/.test(invoiceNo.value.trim())) {
    invoiceError.value = "發票號碼是 2 個大寫英文字母加 8 位數字，例如 AB12345678。";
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
    <template #after-lines="{ lines, setLine, editable }">
      <ul class="ppage__list" data-testid="receipt-units">
        <template v-for="(l, i) in (lines as Line[])" :key="String(l.key)">
          <li v-if="factor(l) > 1" class="ppage__row">
            <span class="ppage__name">{{ l.text }}</span>
            <select v-if="editable" :value="(l.unit as string) ?? 'stock'" :data-testid="`line-unit-${i}`" aria-label="進貨單位" @change="setLine(i, { unit: ($event.target as HTMLSelectElement).value })">
              <option value="purchase">{{ raw(l, "purchase_unit") }}（採購單位）</option>
              <option value="stock">{{ raw(l, "stock_unit") }}（庫存單位）</option>
            </select>
            <span class="ppage__meta" :data-testid="`unit-note-${i}`">入庫 {{ stockQty(l) }} {{ raw(l, "stock_unit") }}</span>
          </li>
        </template>
      </ul>
    </template>
    <template #actions="{ doc, run, busy }">
      <form v-if="doc && doc.status === 'posted'" class="ppage__form" novalidate data-testid="supplier-invoice" @submit.prevent="saveInvoice(run)">
        <p class="ppage__meta">供應商發票：{{ doc.supplier_invoice_no ?? "尚未補填" }}</p>
        <label class="field"><span class="field__label">發票號碼</span><input v-model="invoiceNo" type="text" maxlength="10" data-testid="invoice-no" /></label>
        <label class="field"><span class="field__label">發票日期</span><input v-model="invoiceDate" type="date" data-testid="invoice-date" /></label>
        <p v-if="invoiceError" class="ppage__error" role="alert">{{ invoiceError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="invoice-save">補填供應商發票</button>
      </form>
    </template>
  </DocWorkbench>
</template>
