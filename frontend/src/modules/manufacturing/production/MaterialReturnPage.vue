<script setup lang="ts">
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import MaterialQtyLines from "./MaterialQtyLines.vue";
import { useMaterialDoc } from "./materialDoc";
import { RETURNS } from "./mfgApi";

/** 退料單：由工單的「退料」建立，把領了沒用完的材料退回倉庫（不能超過已領未退的量）。 */
const { cfg, rows } = useMaterialDoc({
  base: RETURNS,
  kind: "mfg_material_return",
  title: "退料單",
  path: "/erp/manufacturing/returns",
  warehouseLabel: "退回哪個倉庫",
});
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把領了沒用完的材料退回倉庫。請從工單按「退料」建立；有批號的材料要填批號。">
    <template #lines="{ editable }">
      <MaterialQtyLines v-model="rows" :editable="editable" lot-hint="填這張工單領過的批號" />
    </template>
  </DocWorkbench>
</template>
