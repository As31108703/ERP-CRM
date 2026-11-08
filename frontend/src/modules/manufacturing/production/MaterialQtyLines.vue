<script setup lang="ts">
import { computed } from "vue";
import { useErpFlags } from "../../shared/production/useErpFlags";
import type { ReturnableLot } from "../../../api/types";
import { fmtQty } from "../../shared/production/qty";
import { type MaterialQtyRow, splitRow } from "./materialDoc";
import "../../shared/production/erp.css";

/**
 * 領料單、退料單的明細：草稿可改數量與批號、刪掉不要的列；之後唯讀。批號欄只在有批號商品時出現。
 * `splittable` 時每列可以「拆成另一個批號」（同一項材料再加一列，例如退料時領自兩個批號）。
 * `lotChoices`（工單用料 id → 後端給的可退批號）有內容的列，批號改成從這些批號選，並顯示各自的可退量。
 */
const props = defineProps<{ modelValue: MaterialQtyRow[]; editable: boolean; lotHint?: string; splittable?: boolean; lotChoices?: Record<string, ReturnableLot[]> }>();

function choicesOf(r: MaterialQtyRow): ReturnableLot[] {
  return (props.lotChoices?.[r.wo_material_id] ?? []).filter((l) => l.lot_no);
}
/** 目前填的批號不在清單中（例如已退完）時仍列出，讓使用者看得到並改掉。 */
const unlisted = (r: MaterialQtyRow): boolean => r.lot_no !== "" && !choicesOf(r).some((l) => l.lot_no === r.lot_no);
const emit = defineEmits<{ "update:modelValue": [rows: MaterialQtyRow[]] }>();
const flags = useErpFlags();
const showLot = computed(() => flags.hasLotItems.value || props.modelValue.some((r) => r.lot_no));

function patch(i: number, change: Partial<MaterialQtyRow>): void {
  emit("update:modelValue", props.modelValue.map((r, idx) => (idx === i ? { ...r, ...change } : r)));
}
function split(i: number): void {
  const next = [...props.modelValue];
  next.splice(i + 1, 0, splitRow(props.modelValue[i]));
  emit("update:modelValue", next);
}
function remove(i: number): void {
  emit("update:modelValue", props.modelValue.filter((_, idx) => idx !== i));
}
</script>

<template>
  <div class="erp-scroll">
    <table class="erp-lines" data-testid="material-lines">
      <thead>
        <tr>
          <th>材料</th>
          <th>數量</th>
          <th v-if="showLot">批號</th>
          <th v-if="editable"><span class="sr-only">動作</span></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(r, i) in modelValue" :key="r.key">
          <td>{{ r.text }}<template v-if="r.unit">（{{ r.unit }}）</template></td>
          <td>
            <input v-if="editable" :value="r.qty" type="text" inputmode="decimal" aria-label="數量" :data-testid="`mline-qty-${i}`" @input="patch(i, { qty: ($event.target as HTMLInputElement).value })" />
            <span v-else class="num">{{ r.qty }}</span>
          </td>
          <td v-if="showLot">
            <select v-if="editable && choicesOf(r).length" :value="r.lot_no" aria-label="批號" :data-testid="`mline-lot-${i}`" @change="patch(i, { lot_no: ($event.target as HTMLSelectElement).value })">
            <option value="">（請選擇批號）</option>
            <option v-if="unlisted(r)" :value="r.lot_no">{{ r.lot_no }}（不在可退的批號中）</option>
            <option v-for="l in choicesOf(r)" :key="l.lot_no!" :value="l.lot_no!">{{ l.lot_no }}（可退 {{ fmtQty(l.qty) }}{{ r.unit ? ` ${r.unit}` : "" }}）</option>
          </select>
          <input v-else-if="editable" :value="r.lot_no" type="text" maxlength="50" aria-label="批號" :placeholder="lotHint ?? '不填依先到期先出'" :data-testid="`mline-lot-${i}`" @input="patch(i, { lot_no: ($event.target as HTMLInputElement).value })" />
            <span v-else>{{ r.lot_no }}</span>
          </td>
          <td v-if="editable">
            <button v-if="splittable && showLot" type="button" class="btn btn--sm btn--ghost" :data-testid="`mline-split-${i}`" @click="split(i)">拆成另一個批號</button>
            <button type="button" class="btn btn--sm btn--ghost" :aria-label="`刪除第 ${i + 1} 列`" @click="remove(i)">刪除</button>
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</template>
