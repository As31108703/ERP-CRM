<script setup lang="ts">
import { nextTick, ref } from "vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { matchItems } from "../../shared/production/docApi";
import { applyMatch, enterToNextCell, pastedRows } from "../../shared/production/lines";
import { type ComponentColumn, type ComponentRow, blankComponent } from "./componentLines";
import "../../shared/production/erp.css";

/**
 * BOM 明細與工單用料的編輯表：每列一項元件（輸入編號或條碼，儲存時以完全相符帶入）、
 * 數量欄位與「倒扣料」勾選。和單據明細一樣：Enter 移到下一格，最後一格 Enter 新增一列；
 * 從 Excel 貼上多格（Tab 分隔，第一欄商品編號或條碼，其餘依序是 `columns`）時，以一次批次查詢
 * 完全相符帶入商品，找不到的列標紅並保留原文字。測試代號以 `prefix` 區分，例如 `bom-line-qty-0`。
 */
const props = defineProps<{ modelValue: ComponentRow[]; columns: ComponentColumn[]; prefix: string; defaults?: Record<string, string> }>();
const emit = defineEmits<{ "update:modelValue": [rows: ComponentRow[]] }>();

const root = ref<HTMLElement | null>(null);
const error = ref("");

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

function onKeydown(e: KeyboardEvent): void {
  enterToNextCell(e, root.value, add, nextTick);
}

async function onPaste(e: ClipboardEvent, start: number): Promise<void> {
  const rows = pastedRows(e.clipboardData?.getData("text") ?? "");
  if (rows === null) return;
  e.preventDefault();
  error.value = "";
  if (!rows.length) return;
  let matches: Awaited<ReturnType<typeof matchItems>> = {};
  try {
    matches = await matchItems(rows.map((r) => r[0]).filter(Boolean));
  } catch (err) {
    error.value = erpErrorMessage(err);
    return;
  }
  const next = [...props.modelValue];
  rows.forEach((cols, k) => {
    const idx = start + k;
    const base = next[idx] ?? blankComponent(props.columns, props.defaults);
    const m = applyMatch(matches[cols[0]]);
    const values = { ...base.values };
    props.columns.forEach((c, ci) => {
      const v = cols[ci + 1];
      if (v !== undefined) values[c.key] = v;
    });
    next[idx] = { ...base, text: cols[0] ?? "", item_id: m.item_id, invalid: m.invalid, hint: m.hint, values };
  });
  emit("update:modelValue", next);
}
</script>

<template>
  <div ref="root" class="erp-lineeditor">
    <div class="erp-scroll">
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
                data-cell
                maxlength="100"
                aria-label="元件的商品編號或條碼"
                :data-testid="`${prefix}-item-${i}`"
                @input="patch(i, { text: ($event.target as HTMLInputElement).value, item_id: null, invalid: false, hint: undefined })"
                @keydown="onKeydown($event)"
                @paste="onPaste($event, i)"
              />
              <span v-if="r.hint" class="erp-line__hint">{{ r.hint }}</span>
            </td>
            <td v-for="c in columns" :key="c.key">
              <input
                :value="r.values[c.key]"
                type="text"
                data-cell
                :inputmode="c.kind === 'text' ? 'text' : 'decimal'"
                :aria-label="c.label"
                :data-testid="`${prefix}-${c.key}-${i}`"
                @input="setValue(i, c.key, ($event.target as HTMLInputElement).value)"
                @keydown="onKeydown($event)"
              />
            </td>
            <td>
              <input
                :checked="r.backflush"
                type="checkbox"
                data-cell
                aria-label="倒扣料（完工入庫時自動扣料）"
                :data-testid="`${prefix}-backflush-${i}`"
                @change="patch(i, { backflush: ($event.target as HTMLInputElement).checked })"
                @keydown="onKeydown($event)"
              />
            </td>
            <td><button type="button" class="btn btn--sm btn--ghost" :aria-label="`刪除第 ${i + 1} 列`" @click="remove(i)">刪除</button></td>
          </tr>
        </tbody>
      </table>
    </div>
    <p class="ppage__meta">可以從 Excel 一次貼上多列：第一欄商品編號或條碼，其餘依序是{{ columns.map((c) => `「${c.label}」`).join("") }}。</p>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`${prefix}-paste-error`">{{ error }}</p>
    <button type="button" class="btn btn--sm" :data-testid="`${prefix}-add`" @click="add">新增一列</button>
  </div>
</template>
