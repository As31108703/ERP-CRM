<script setup lang="ts">
import { computed, nextTick, ref } from "vue";
import type { EditableLine, LineColumn, WarehouseOut } from "../../../api/types";
import { authErrorMessage } from "../../../lib/authErrors";
import { matchItems } from "./docApi";
import { blankLine } from "./lines";
import { isQty } from "./qty";
import "./erp.css";

/**
 * 明細編輯：Enter 移到下一格，最後一格 Enter 新增一列。貼上 Excel（Tab 分隔，
 * 第一欄商品編號或條碼，其餘依序是 `columns`）時，以一次批次查詢完全相符帶入商品；
 * 找不到的列標紅並保留原文字，不做模糊比對。數量一律是字串。
 */
const props = withDefaults(
  defineProps<{
    modelValue: EditableLine[];
    columns: LineColumn[];
    showWarehouse: boolean;
    showLot: boolean;
    warehouses?: WarehouseOut[];
    allowFraction?: boolean;
    allowZero?: boolean;
    /** 明細倉庫沒選時的說明（有表頭倉庫時是「同表頭倉庫」）。 */
    warehouseEmptyLabel?: string;
  }>(),
  { warehouses: () => [], allowFraction: false, allowZero: false, warehouseEmptyLabel: "（請選擇）" },
);
const emit = defineEmits<{ "update:modelValue": [lines: EditableLine[]] }>();

const root = ref<HTMLElement | null>(null);
const error = ref("");

const lines = computed(() => props.modelValue);

function patch(i: number, change: Partial<EditableLine>): void {
  const next = lines.value.map((l, idx) => (idx === i ? { ...l, ...change } : l));
  emit("update:modelValue", next);
}

function onItemInput(i: number, text: string): void {
  patch(i, { text, item_id: null, invalid: false, hint: undefined });
}

function onKeydown(e: KeyboardEvent): void {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const cells = Array.from(root.value?.querySelectorAll<HTMLElement>("[data-cell]") ?? []);
  const at = cells.indexOf(e.target as HTMLElement);
  const next = cells[at + 1];
  if (next) return next.focus();
  emit("update:modelValue", [...lines.value, blankLine()]);
  void nextTick(() => {
    const all = Array.from(root.value?.querySelectorAll<HTMLElement>("[data-cell]") ?? []);
    all[at + 1]?.focus();
  });
}

async function onPaste(e: ClipboardEvent, start: number): Promise<void> {
  const text = e.clipboardData?.getData("text") ?? "";
  if (!/[\t\n]/.test(text)) return;
  e.preventDefault();
  error.value = "";
  const rows = text.split(/\r?\n/).filter((r) => r.trim() !== "").map((r) => r.split("\t").map((c) => c.trim()));
  if (!rows.length) return;
  let matches: Awaited<ReturnType<typeof matchItems>> = {};
  try {
    matches = await matchItems(rows.map((r) => r[0]).filter(Boolean));
  } catch (err) {
    error.value = authErrorMessage(err);
    return;
  }
  const next = [...lines.value];
  rows.forEach((cols, k) => {
    const idx = start + k;
    const line: EditableLine = { ...(next[idx] ?? blankLine()), text: cols[0] ?? "", item_id: null, invalid: false, hint: undefined };
    const hit = matches[cols[0]];
    if (hit && !hit.archived) {
      line.item_id = hit.item_id;
      line.item_type = hit.item_type;
      line.tax_type = hit.tax_type;
    } else {
      line.invalid = true;
      line.hint = hit ? "這個商品已經封存" : "找不到這個編號或條碼";
    }
    props.columns.forEach((c, ci) => {
      const v = cols[ci + 1];
      if (v !== undefined) (line as unknown as Record<string, string>)[c.key] = v;
    });
    next[idx] = line;
  });
  emit("update:modelValue", next);
}

function remove(i: number): void {
  const next = lines.value.filter((_, idx) => idx !== i);
  emit("update:modelValue", next.length ? next : [blankLine()]);
}

function cellBad(l: EditableLine, c: LineColumn): boolean {
  const v = l[c.key] ?? "";
  if (c.kind !== "qty" || v === "") return false;
  if (props.allowZero && /^0+(\.0{1,4})?$/.test(v)) return false;
  return !isQty(v, props.allowFraction);
}
</script>

<template>
  <div ref="root" class="erp-lineeditor">
    <table class="erp-lines">
      <thead>
        <tr>
          <th>商品</th>
          <th v-if="showWarehouse">倉庫</th>
          <th v-if="showLot">批號</th>
          <th v-for="c in columns" :key="c.key">{{ c.label }}</th>
          <th><span class="sr-only">刪除</span></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(l, i) in lines" :key="l.key" :class="{ 'erp-line--bad': l.invalid }">
          <td>
            <input
              :value="l.text"
              type="text"
              data-field="item"
              data-cell
              aria-label="商品編號或條碼"
              :data-testid="`line-item-${i}`"
              @input="onItemInput(i, ($event.target as HTMLInputElement).value)"
              @keydown="onKeydown($event)"
              @paste="onPaste($event, i)"
            />
            <span v-if="l.hint" class="erp-line__hint">{{ l.hint }}</span>
          </td>
          <td v-if="showWarehouse">
            <select :value="l.warehouse_id" data-cell :data-testid="`line-warehouse-${i}`" @change="patch(i, { warehouse_id: ($event.target as HTMLSelectElement).value })" @keydown="onKeydown($event)">
              <option value="">{{ warehouseEmptyLabel }}</option>
              <option v-for="w in warehouses" :key="w.id" :value="w.id">{{ w.name }}</option>
            </select>
          </td>
          <td v-if="showLot">
            <input :value="l.lot_no" type="text" data-cell :data-testid="`line-lot-${i}`" @input="patch(i, { lot_no: ($event.target as HTMLInputElement).value })" @keydown="onKeydown($event)" />
          </td>
          <td v-for="c in columns" :key="c.key">
            <input
              :value="l[c.key]"
              type="text"
              :inputmode="c.kind === 'text' ? 'text' : 'decimal'"
              data-cell
              :aria-invalid="cellBad(l, c) || undefined"
              :data-testid="`line-${c.key}-${i}`"
              @input="patch(i, { [c.key]: ($event.target as HTMLInputElement).value })"
              @keydown="onKeydown($event)"
            />
          </td>
          <td><button type="button" class="btn btn--sm btn--ghost" :aria-label="`刪除第 ${i + 1} 列`" @click="remove(i)">刪除</button></td>
        </tr>
      </tbody>
    </table>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
  </div>
</template>
