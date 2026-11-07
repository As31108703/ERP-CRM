<script setup lang="ts">
import { computed } from "vue";
import { useErpFlags } from "../../shared/production/useErpFlags";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import MaterialQtyLines from "./MaterialQtyLines.vue";
import { useMaterialDoc } from "./materialDoc";
import { RETURNS } from "./mfgApi";

/**
 * 退料單：由工單的「退料」建立，把領了沒用完的材料退回倉庫（不能超過已領未退的量）。
 * 有批號的材料只能填這張工單已確認的領料單領出過的批號（否則後端回 `lot_missing`，訊息照原文顯示）；
 * 同一項材料領自兩個批號時，「拆成另一個批號」分成兩列。
 */
const { cfg, rows } = useMaterialDoc({
  base: RETURNS,
  kind: "mfg_material_return",
  title: "退料單",
  path: "/erp/manufacturing/returns",
  warehouseLabel: "退回哪個倉庫",
});
const flags = useErpFlags();
const showLot = computed(() => flags.hasLotItems.value || rows.value.some((r) => r.lot_no));
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把領了沒用完的材料退回倉庫。請從工單按「退料」建立；有批號的材料要填批號。">
    <template #lines="{ editable }">
      <MaterialQtyLines v-model="rows" :editable="editable" splittable lot-hint="填這張工單領過的批號" />
      <p v-if="editable && showLot" class="ppage__meta" data-testid="return-lot-hint">
        批號只能填這張工單已確認的領料單實際領出的批號；打錯或填了別張工單的批號時不能儲存。同一項材料領自兩個批號時，按「拆成另一個批號」分成兩列，各填數量與批號。
      </p>
    </template>
  </DocWorkbench>
</template>
