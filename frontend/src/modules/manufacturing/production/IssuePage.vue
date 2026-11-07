<script setup lang="ts">
import type { DocOut } from "../../../api/types";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import MaterialQtyLines from "./MaterialQtyLines.vue";
import { useMaterialDoc } from "./materialDoc";
import { ISSUES } from "./mfgApi";

/**
 * 領料單：由工單的「領料」建立，帶入還沒領足的非倒扣料。超過應領量時要填超領原因（後端回
 * `issue_reason_required` 時原因欄標紅）。委外工單的領料是「發料到協力廠」，材料移到協力廠倉：
 * 標題取自後端流程列上這張單的名稱，也不檢查超領（不顯示超領原因）。
 */
const isSend = (doc: DocOut | null): boolean => doc?.subcontract === true;
const { cfg, rows } = useMaterialDoc({
  base: ISSUES,
  kind: "mfg_issue",
  title: "領料單",
  path: "/erp/manufacturing/issues",
  warehouseLabel: "從哪個倉庫領料",
  titleOf: (doc) => doc.flow.find((f) => f.id === doc.id)?.label || "領料單",
  extraFields: [
    { key: "over_issue_reason", label: "超領原因", type: "text", errorCodes: ["issue_reason_required"], hint: "領的量超過應領量時必填，例如報廢或試做。", visibleIf: ({ doc }) => !isSend(doc) },
  ],
});
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="從倉庫領出材料給工單使用；委外工單則是把材料發到協力廠。請從工單按「領料」或「發料到協力廠」建立，會帶入還沒領足的數量。">
    <template #lines="{ editable }">
      <MaterialQtyLines v-model="rows" :editable="editable" />
    </template>
  </DocWorkbench>
</template>
