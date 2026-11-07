<script setup lang="ts">
import { computed } from "vue";
import { useErpFlags } from "../../shared/production/useErpFlags";
import { type MaterialQtyRow, splitRow } from "./materialDoc";
import "../../shared/production/erp.css";

/**
 * 領料單、退料單的明細：草稿可改數量與批號、刪掉不要的列；之後唯讀。批號欄只在有批號商品時出現。
 * `splittable` 時每列可以「拆成另一個批號」（同一項材料再加一列，例如退料時領自兩個批號）。
 */
const props = defineProps<{ modelValue: MaterialQtyRow[]; editable: boolean; lotHint?: string; splittable?: boolean }>();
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
            <input v-if="editable" :value="r.lot_no" type="text" maxlength="50" aria-label="批號" :placeholder="lotHint ?? '不填依先到期先出'" :data-testid="`mline-lot-${i}`" @input="patch(i, { lot_no: ($event.target as HTMLInputElement).value })" />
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
