<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import LineItemExtras from "../../shared/production/LineItemExtras.vue";
import { NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";

const cfg: DocConfig = {
  base: "/api/v1/inventory/openings",
  kind: "inv_opening",
  title: "期初開帳單",
  path: "/erp/inventory/openings",
  writePermission: "inventory:manage",
  headerFields: [NOTES_FIELD],
  columns: [QTY_COLUMN, { ...PRICE_COLUMN, label: "單位成本（元）" }],
  priceField: "unit_cost_minor",
  keepKeys: ["expiry_date"],
  allowFraction: true,
};
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把開帳日當天的庫存數量與單位成本一次建進系統。單據日期一律是開帳日；開帳前的交易請留在舊系統。">
    <template #after-lines="{ lines, setLine, editable }">
      <LineItemExtras :lines="(lines as Record<string, unknown>[])" :set-line="setLine" :editable="editable" expiry />
    </template>
  </DocWorkbench>
</template>
