<script setup lang="ts">
import { computed } from "vue";
import type { CollectionLabel } from "../platformApi";

/**
 * 用量：各集合筆數的合計，展開後列出有資料的集合（名稱照登後端 `collections`）。
 * `full` 時直接列出所有集合（公司詳情）。
 */
const props = withDefaults(defineProps<{ usage: Record<string, number>; collections: CollectionLabel[]; full?: boolean }>(), { full: false });

const total = computed(() => Object.values(props.usage).reduce((sum, n) => sum + n, 0));
const rows = computed(() =>
  props.collections
    .map((c) => ({ name: c.name, label: c.label, count: props.usage[c.name] ?? 0 }))
    .filter((r) => props.full || r.count > 0),
);
</script>

<template>
  <ul v-if="full" class="usage-list" data-testid="usage-list">
    <li v-for="r in rows" :key="r.name">
      <span>{{ r.label }}</span>
      <span class="num">{{ r.count }}</span>
    </li>
  </ul>
  <span v-else-if="rows.length === 0" class="num" data-testid="usage-total">0 筆</span>
  <details v-else data-testid="usage">
    <summary><span class="num" data-testid="usage-total">{{ total }}</span> 筆</summary>
    <ul>
      <li v-for="r in rows" :key="r.name">{{ r.label }} <span class="num">{{ r.count }}</span></li>
    </ul>
  </details>
</template>

<style scoped>
.usage-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 180px), 1fr));
  gap: 4px 16px;
}
.usage-list li {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  border-bottom: 1px dashed var(--line);
  padding: 2px 0;
}
</style>
