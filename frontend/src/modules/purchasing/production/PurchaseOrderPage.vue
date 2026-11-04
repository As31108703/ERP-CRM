<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";

const cfg: DocConfig = {
  base: "/api/v1/purchasing/orders",
  kind: "pur_order",
  title: "採購單",
  path: "/erp/purchasing/orders",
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
  keepKeys: ["unit", "tax_type", "discount_pct", "expected_date", "description"],
  allowFraction: true,
  secondary: (doc) => (doc.status === "confirmed" || doc.status === "partially_received" ? [{ verb: "close", label: "結案" }] : []),
  converts: (doc) =>
    doc.status === "confirmed" || doc.status === "partially_received"
      ? [{ key: "receipt", label: "轉進貨", base: "/api/v1/purchasing/receipts", path: "/erp/purchasing/receipts", body: (d) => ({ source_kind: "pur_order", source_id: d.id }) }]
      : [],
};
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="向供應商下的訂單。確認後不能再改；貨到了按「轉進貨」，會帶入還沒收的數量。" />
</template>
