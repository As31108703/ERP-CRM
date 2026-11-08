<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { DrillOut, ReportColumn, ReportDrill } from "../../../api/types";
import Dialog from "../../../ui/Dialog.vue";
import { asApiError } from "./components/accountingApi";
import { cellText, fetchDrill } from "./components/ledgerApi";
import PlainError from "./components/PlainError.vue";

/**
 * 追查一個數字：列出組成它的傳票（`GET /reports/drill`）。一個數字可以有多組追查條件
 * （例如累積盈虧），每組各問一次，傳票依序接在一起；欄名用第一組回應的。欄名由後端給；
 * 傳票摘要（`summary` 欄）一律排在第一欄，點下去打開那張傳票，再從傳票點到業務單據。
 */
const props = defineProps<{ drills: ReportDrill[] | null; title?: string }>();
const emit = defineEmits<{ close: [] }>();

const data = shallowRef<DrillOut | null>(null);
const error = ref<ApiError | null>(null);
const loading = ref(false);
let seq = 0;

watch(
  () => props.drills,
  async (list) => {
    const mine = ++seq;
    data.value = null;
    error.value = null;
    if (!list || list.length === 0) return;
    loading.value = true;
    try {
      const parts = await Promise.all(list.map((d) => fetchDrill(d)));
      if (mine === seq) data.value = { columns: parts[0]?.columns ?? [], rows: parts.flatMap((p) => p.rows) };
    } catch (err) {
      if (mine === seq) error.value = asApiError(err, "讀不到組成這個數字的傳票，請稍後再試。");
    } finally {
      if (mine === seq) loading.value = false;
    }
  },
  { immediate: true },
);

/** 摘要欄排第一，其他欄位照後端順序。 */
const columns = computed<ReportColumn[]>(() => {
  const cols = data.value?.columns ?? [];
  return [...cols.filter((c) => c.key === "summary"), ...cols.filter((c) => c.key !== "summary")];
});
</script>

<template>
  <Dialog :open="drills !== null" :title="title || '這個數字由哪些傳票組成'" code="DRILL" wide @close="emit('close')">
    <div class="drill" data-testid="drill-dialog">
      <PlainError :error="error" testid="drill-error" />
      <p v-if="loading" class="drill__meta">讀取中…</p>
      <p v-if="data && data.rows.length === 0" class="drill__meta" data-testid="drill-empty">這段期間沒有傳票。</p>
      <div v-if="data && data.rows.length" class="drill__wrap">
        <table class="drill__table">
          <thead>
            <tr>
              <th v-for="c in columns" :key="c.key" scope="col" :class="{ num: c.numeric }">{{ c.label }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(r, i) in data.rows" :key="i" data-testid="drill-row">
              <td v-for="c in columns" :key="c.key" :class="{ num: c.numeric }">
                <RouterLink v-if="c.key === 'summary' && r.voucher_id" :to="`/erp/accounting/vouchers/${encodeURIComponent(r.voucher_id)}`" @click="emit('close')">
                  {{ cellText(r.cells[c.key], c.numeric) }}
                </RouterLink>
                <template v-else>{{ cellText(r.cells[c.key], c.numeric) }}</template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </Dialog>
</template>

<style scoped>
.drill {
  display: grid;
  gap: 8px;
}
.drill__meta {
  margin: 0;
  color: var(--ink-dim);
}
.drill__wrap {
  overflow-x: auto;
  max-width: 100%;
}
.drill__table {
  width: 100%;
  border-collapse: collapse;
}
.drill__table th,
.drill__table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--line);
  text-align: left;
}
.drill__table .num {
  text-align: right;
  white-space: nowrap;
}
.drill__table a {
  color: var(--accent);
}
</style>
