<script setup lang="ts">
import { ref } from "vue";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import EstimatedMargin from "../../shared/production/EstimatedMargin.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";
import InvoicePanel from "../../einvoice/production/InvoicePanel.vue";

const returnSpec = {
  key: "return",
  label: "開銷貨退回",
  base: "/api/v1/sales/returns",
  path: "/erp/sales/returns",
  body: (d: { id: string }) => ({ source_kind: "sal_shipment", source_id: d.id, shipment_id: d.id }),
};

const cfg: DocConfig = {
  base: "/api/v1/sales/shipments",
  kind: "sal_shipment",
  title: "出貨單",
  path: "/erp/sales/shipments",
  writePermission: "sales:write",
  headerFields: [
    DATE_FIELD,
    { key: "carrier", label: "物流業者", type: "text" },
    { key: "tracking_no", label: "物流單號", type: "text" },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, PRICE_COLUMN],
  priceField: "unit_price_minor",
  keepKeys: ["description", "tax_type", "discount_pct", "discount_minor", "source_line_id"],
  allowFraction: true,
  converts: (doc) => (doc.status === "posted" ? [returnSpec] : []),
  alternatives: { sal_return: returnSpec },
};

type Line = Record<string, unknown>;
/** 出貨單的價格規則來自訂單（出貨不重新套用），這裡只顯示名稱。 */
function ruleLines(d: { lines: Line[] }): { key: string; name: string; label: string }[] {
  return d.lines
    .filter((l) => typeof l.applied_rule_label === "string" && l.applied_rule_label)
    .map((l, i) => ({ key: String(l.id ?? i), name: String(l.item_name ?? l.description ?? "商品"), label: String(l.applied_rule_label) }));
}

const carrier = ref("");
const tracking = ref("");
const trackingError = ref("");
async function saveTracking(run: (verb: string, body?: Record<string, unknown>) => Promise<boolean>): Promise<void> {
  trackingError.value = "";
  if (!carrier.value.trim() || !tracking.value.trim()) {
    trackingError.value = "請填寫物流業者與物流單號。";
    return;
  }
  await run("set_tracking", { carrier: carrier.value.trim(), tracking_no: tracking.value.trim() });
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="實際出貨。過帳後庫存才會減少；已開發票或已有退回的出貨單不能作廢，要退貨請開銷貨退回。">
    <template #header-extra="{ doc }">
      <InvoicePanel
        v-if="doc && typeof doc.id === 'string' && doc.status !== 'draft'"
        source-kind="shipment"
        :source-id="doc.id"
        :invoice-by="typeof doc.invoice_by === 'string' ? doc.invoice_by : null"
        :channel-account-id="typeof doc.channel_account_id === 'string' ? doc.channel_account_id : null"
        :at="typeof doc.order_date === 'string' ? doc.order_date : null"
      />
    </template>
    <template #after-lines="{ doc }">
      <ul v-if="doc && ruleLines(doc).length" class="ppage__list" data-testid="shipment-rules">
        <li v-for="r in ruleLines(doc)" :key="r.key" class="ppage__meta">{{ r.name }}：價格規則「{{ r.label }}」（從訂單帶入；要不套用請改訂單）</li>
      </ul>
      <EstimatedMargin :doc="doc" />
    </template>
    <template #actions="{ doc, run, busy, canWrite }">
      <form v-if="canWrite && doc && doc.status === 'posted'" class="ppage__form" novalidate data-testid="tracking-form" @submit.prevent="saveTracking(run)">
        <p class="ppage__meta">物流：{{ doc.carrier ?? "未填" }} {{ doc.tracking_no ?? "" }}</p>
        <label class="field"><span class="field__label">物流業者</span><input v-model="carrier" type="text" maxlength="60" data-testid="tracking-carrier" /></label>
        <label class="field"><span class="field__label">物流單號</span><input v-model="tracking" type="text" maxlength="60" data-testid="tracking-no" /></label>
        <p v-if="trackingError" class="ppage__error" role="alert">{{ trackingError }}</p>
        <button type="submit" class="btn" :disabled="busy" data-testid="tracking-save">填寫物流單號</button>
      </form>
    </template>
  </DocWorkbench>
</template>
