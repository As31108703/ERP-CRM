<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { NOTES_FIELD, QTY_COLUMN, qtyLeft } from "../../shared/production/docColumns";
import { fmtQty } from "../../shared/production/qty";

type Line = Record<string, unknown>;
const rawOf = (l: Line): Line => (l.raw as Line | undefined) ?? {};
const limit = (l: Line): number | null => (rawOf(l).received_qty === undefined ? null : qtyLeft(rawOf(l).received_qty, rawOf(l).returned_qty));

const cfg: DocConfig = {
  base: "/api/v1/purchasing/returns",
  kind: "pur_return",
  title: "進貨退出單",
  path: "/erp/purchasing/returns",
  writePermission: "purchasing:write",
  headerFields: [NOTES_FIELD],
  columns: [QTY_COLUMN],
  keepKeys: ["receipt_line_id"],
  allowFraction: true,
  noCreate: true,
  checkLine: (row, i, source) => {
    const max = limit(source);
    return max !== null && Number(row.qty) > max ? `第 ${i + 1} 列最多可退 ${fmtQty(String(max))}（已進貨扣掉已退出的數量）。` : null;
  },
};
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把已進貨的商品退還供應商。請從進貨單按「開進貨退出」建立；退出數量不能超過已進貨扣掉已退出的數量。">
    <template #after-lines="{ lines }">
      <ul class="ppage__list">
        <template v-for="(l, i) in (lines as Line[])" :key="String(l.key)">
          <li v-if="limit(l) !== null" class="ppage__meta" :data-testid="`return-limit-${i}`">{{ l.text }}：最多可退 {{ fmtQty(String(limit(l))) }}</li>
        </template>
      </ul>
    </template>
  </DocWorkbench>
</template>
