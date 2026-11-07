<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, QTY_COLUMN } from "../../shared/production/docColumns";

const cfg: DocConfig = {
  base: "/api/v1/inventory/transfers",
  kind: "inv_transfer",
  title: "調撥單",
  path: "/erp/inventory/transfers",
  writePermission: "inventory:write",
  headerFields: [
    DATE_FIELD,
    { key: "from_warehouse_id", label: "從哪個倉庫", type: "warehouse", required: true, always: true },
    { key: "to_warehouse_id", label: "調到哪個倉庫", type: "warehouse", required: true, always: true },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN],
  allowFraction: true,
  // 調撥一律從表頭的來源倉移到目的倉，後端不看明細的倉庫
  lineWarehouse: false,
};
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把商品從一個倉庫移到另一個倉庫。來源倉庫的數量不夠時不能過帳。" />
</template>
