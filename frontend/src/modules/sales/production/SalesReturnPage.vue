<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { NOTES_FIELD, QTY_COLUMN, qtyLeft } from "../../shared/production/docColumns";
import { fmtQty } from "../../shared/production/qty";

type Line = Record<string, unknown>;
const rawOf = (l: Line): Line => (l.raw as Line | undefined) ?? {};
/** 最多可退 = 已出貨 − 已退回；後端沒給已出貨數量時不在前端限制（由後端 `return_qty_exceeds` 把關）。 */
const limit = (l: Line): number | null => (rawOf(l).shipped_qty === undefined ? null : qtyLeft(rawOf(l).shipped_qty, rawOf(l).returned_qty));

const cfg: DocConfig = {
  base: "/api/v1/sales/returns",
  kind: "sal_return",
  title: "銷貨退回單",
  path: "/erp/sales/returns",
  writePermission: "sales:write",
  headerFields: [
    {
      key: "disposition",
      label: "退回的商品怎麼處理",
      type: "select",
      required: true,
      options: [{ value: "restock", label: "放回庫存" }, { value: "scrap", label: "報廢" }],
    },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, { key: "allowance", label: "折讓金額（元）", kind: "money" }],
  keepKeys: ["shipment_line_id"],
  allowZeroQty: true,
  allowFraction: true,
  noCreate: true,
  checkLine: (row, i, source) => {
    const max = limit(source);
    return max !== null && Number(row.qty) > max ? `第 ${i + 1} 列最多可退 ${fmtQty(String(max))}（已出貨扣掉已退回的數量），請調整數量。` : null;
  },
};
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="客戶退貨。請從出貨單按「開銷貨退回」建立；退回數量不能超過已出貨扣掉已退回的數量。">
    <template #after-lines="{ lines }">
      <ul class="ppage__list">
        <template v-for="(l, i) in (lines as Line[])" :key="String(l.key)">
          <li v-if="limit(l) !== null" class="ppage__meta" :data-testid="`return-limit-${i}`">{{ l.text }}：最多可退 {{ fmtQty(String(limit(l))) }}</li>
        </template>
      </ul>
    </template>
  </DocWorkbench>
</template>
