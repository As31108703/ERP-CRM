<script setup lang="ts">
import { type ComponentColumn, type ComponentRow, blankComponent } from "./componentLines";
import "../../shared/production/erp.css";

/**
 * BOM 明細與工單用料的編輯表：每列一項元件（輸入編號或條碼，儲存時以完全相符帶入）、
 * 數量欄位與「倒扣料」勾選。測試代號以 `prefix` 區分，例如 `bom-line-qty-0`。
 */
const props = defineProps<{ modelValue: ComponentRow[]; columns: ComponentColumn[]; prefix: string; defaults?: Record<string, string> }>();
const emit = defineEmits<{ "update:modelValue": [rows: ComponentRow[]] }>();

function patch(i: number, change: Partial<ComponentRow>): void {
  emit("update:modelValue", props.modelValue.map((r, idx) => (idx === i ? { ...r, ...change } : r)));
}
function setValue(i: number, key: string, value: string): void {
  patch(i, { values: { ...props.modelValue[i].values, [key]: value } });
}
function add(): void {
  emit("update:modelValue", [...props.modelValue, blankComponent(props.columns, props.defaults)]);
}
function remove(i: number): void {
  const next = props.modelValue.filter((_, idx) => idx !== i);
  emit("update:modelValue", next.length ? next : [blankComponent(props.columns, props.defaults)]);
}
</script>

<template>
  <div class="erp-lineeditor">
    <table class="erp-lines">
      <thead>
        <tr>
          <th>元件</th>
          <th v-for="c in columns" :key="c.key">{{ c.label }}</th>
          <th>倒扣料</th>
          <th><span class="sr-only">刪除</span></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(r, i) in modelValue" :key="r.key" :class="{ 'erp-line--bad': r.invalid }">
          <td>
            <input
              :value="r.text"
              type="text"
              data-field="item"
              maxlength="100"
              aria-label="元件的商品編號或條碼"
              :data-testid="`${prefix}-item-${i}`"
              @input="patch(i, { text: ($event.target as HTMLInputElement).value, item_id: null, invalid: false, hint: undefined })"
            />
            <span v-if="r.hint" class="erp-line__hint">{{ r.hint }}</span>
          </td>
          <td v-for="c in columns" :key="c.key">
            <input
              :value="r.values[c.key]"
              type="text"
              :inputmode="c.kind === 'text' ? 'text' : 'decimal'"
              :aria-label="c.label"
              :data-testid="`${prefix}-${c.key}-${i}`"
              @input="setValue(i, c.key, ($event.target as HTMLInputElement).value)"
            />
          </td>
          <td>
            <input
              :checked="r.backflush"
              type="checkbox"
              aria-label="倒扣料（完工入庫時自動扣料）"
              :data-testid="`${prefix}-backflush-${i}`"
              @change="patch(i, { backflush: ($event.target as HTMLInputElement).checked })"
            />
          </td>
          <td><button type="button" class="btn btn--sm btn--ghost" :aria-label="`刪除第 ${i + 1} 列`" @click="remove(i)">刪除</button></td>
        </tr>
      </tbody>
    </table>
    <button type="button" class="btn btn--sm" :data-testid="`${prefix}-add`" @click="add">新增一列</button>
  </div>
</template>
