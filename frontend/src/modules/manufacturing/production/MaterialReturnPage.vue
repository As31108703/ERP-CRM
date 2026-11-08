<script setup lang="ts">
import { computed, ref } from "vue";
import { get } from "../../../api/client";
import type { DocOut, ReturnableLot, WoMaterialOut } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpFlags } from "../../shared/production/useErpFlags";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import MaterialQtyLines from "./MaterialQtyLines.vue";
import { useMaterialDoc } from "./materialDoc";
import { RETURNS, WORK_ORDERS } from "./mfgApi";

/**
 * 退料單：由工單的「退料」建立，把領了沒用完的材料退回倉庫（不能超過已領未退的量）。
 * 有批號的材料只能退這張工單領出、還沒退回的批號：批號從工單用料的 `returnable_lots`（後端給的批號與
 * 可退量）選；後端仍不接受時回 `lot_missing`，訊息照原文顯示。同一項材料領自兩個批號時，「拆成另一個批號」
 * 分成兩列。委外工單不能退料（後端回 `payload_invalid`，訊息照原文顯示）。
 */
const { cfg, rows } = useMaterialDoc({
  base: RETURNS,
  kind: "mfg_material_return",
  title: "退料單",
  path: "/erp/manufacturing/returns",
  warehouseLabel: "退回哪個倉庫",
});
/** 工單用料 id → 可退的批號（取自工單）。 */
const lotChoices = ref<Record<string, ReturnableLot[]>>({});
const lotsError = ref("");
let lotSeq = 0;
async function loadLots(doc: DocOut | null): Promise<void> {
  const mine = ++lotSeq;
  lotChoices.value = {};
  lotsError.value = "";
  const id = doc?.work_order_id;
  if (typeof id !== "string" || !id || doc?.status !== "draft") return;
  try {
    const wo = await get<{ materials?: WoMaterialOut[] }>(`${WORK_ORDERS}/${encodeURIComponent(id)}`);
    if (mine !== lotSeq) return;
    lotChoices.value = Object.fromEntries((wo.materials ?? []).map((m) => [m.id, m.returnable_lots ?? []]));
  } catch (err) {
    if (mine === lotSeq) lotsError.value = `讀不到工單的可退批號，請直接填寫批號：${erpErrorMessage(err)}`;
  }
}
const loadRows = cfg.onLoad;
cfg.onLoad = (doc) => {
  loadRows?.(doc);
  void loadLots(doc);
};
const flags = useErpFlags();
const showLot = computed(() => flags.hasLotItems.value || rows.value.some((r) => r.lot_no));
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="把領了沒用完的材料退回倉庫。請從工單按「退料」建立；有批號的材料要填批號。">
    <template #lines="{ editable }">
      <MaterialQtyLines v-model="rows" :editable="editable" splittable :lot-choices="lotChoices" lot-hint="填這張工單領過的批號" />
      <p v-if="lotsError" class="ppage__error" role="alert" data-testid="return-lots-error">{{ lotsError }}</p>
      <p v-if="editable && showLot" class="ppage__meta" data-testid="return-lot-hint">
        批號只能選這張工單領出、還沒退回的批號，括號內是各批號還可以退的量。同一項材料領自兩個批號時，按「拆成另一個批號」分成兩列，各選批號、各填數量。
      </p>
    </template>
  </DocWorkbench>
</template>
