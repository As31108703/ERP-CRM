<script setup lang="ts">
import { computed } from "vue";
import { RouterLink } from "vue-router";
import type { OpenItemOut } from "../../../../api/types";
import { docPath } from "../../../shared/production/routes";
import { parseAmount, yuan } from "../components/voucherApi";
import "./money.css";

/**
 * 這次收（付）的錢要抵哪幾筆：每筆還沒收（付）完的單據一列，勾選後填這次抵多少（預設是剩下的全部）。
 * `modelValue` 是「未沖項目 id → 金額字串」，有鍵就是勾選。到期日、剩多少、是否逾期都照後端給的。
 */
const props = defineProps<{ items: OpenItemOut[]; modelValue: Record<string, string>; title: string; disabled?: boolean }>();
const emit = defineEmits<{ "update:modelValue": [value: Record<string, string>] }>();

function toggle(item: OpenItemOut, on: boolean): void {
  const next = { ...props.modelValue };
  if (on) next[item.id] = yuan(item.open_amount);
  else delete next[item.id];
  emit("update:modelValue", next);
}

function setAmount(id: string, text: string): void {
  emit("update:modelValue", { ...props.modelValue, [id]: text });
}

const total = computed(() => Object.values(props.modelValue).reduce((s, t) => s + (parseAmount(t) ?? 0), 0));
const link = (i: OpenItemOut) => (i.doc_kind && i.doc_id ? docPath(i.doc_kind, i.doc_id) : null);
</script>

<template>
  <fieldset class="alloc money-form__wide" data-testid="alloc-list">
    <legend class="field__label">{{ title }}</legend>
    <p v-if="items.length === 0" class="ppage__empty" data-testid="alloc-empty">沒有還沒結清的單據。</p>
    <ul v-else class="alloc__list">
      <li v-for="i in items" :key="i.id" class="alloc__row" :data-testid="`alloc-row-${i.id}`">
        <label class="alloc__pick">
          <input type="checkbox" :checked="i.id in modelValue" :disabled="disabled" :data-testid="`alloc-check-${i.id}`" @change="toggle(i, ($event.target as HTMLInputElement).checked)" />
          <span class="alloc__doc">
            <RouterLink v-if="link(i)" :to="link(i)!">{{ i.doc_no ?? "單據" }}</RouterLink>
            <template v-else>{{ i.doc_no ?? "單據" }}</template>
          </span>
        </label>
        <span class="ppage__meta">
          {{ i.doc_date }}<template v-if="i.due_date"> · 到期 {{ i.due_date }}</template> ·
          <span :class="{ 'money-overdue': i.overdue }" :data-testid="`alloc-open-${i.id}`">還有 <span class="num">{{ yuan(i.open_amount) }}</span> 元<template v-if="i.overdue">（已逾期）</template></span>
        </span>
        <label v-if="i.id in modelValue" class="field alloc__amount">
          <span class="field__label">這次抵（元）</span>
          <input :value="modelValue[i.id]" type="text" inputmode="numeric" :disabled="disabled" :data-testid="`alloc-amount-${i.id}`" @input="setAmount(i.id, ($event.target as HTMLInputElement).value)" />
        </label>
      </li>
    </ul>
    <p v-if="items.length" class="ppage__meta" data-testid="alloc-total">勾選合計 <span class="num">{{ yuan(total) }}</span> 元</p>
  </fieldset>
</template>

<style scoped>
.alloc { border: 0; margin: 0; padding: 0; display: grid; gap: 8px; }
.alloc__list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
.alloc__row { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) minmax(8em, 0.8fr); gap: 4px 12px; align-items: center; padding: 6px 0; border-bottom: 1px solid var(--line); }
.alloc__pick { display: inline-flex; gap: 6px; align-items: center; }
.alloc__amount { margin: 0; }
@media (max-width: 760px) {
  .alloc__row { grid-template-columns: 1fr; }
}
</style>
