<script setup lang="ts">
import { ref, shallowRef, watch } from "vue";
import type { ApiError } from "../../../../api/client";
import type { ReportDrill, ReportOut, ReportRow } from "../../../../api/types";
import { downloadFile } from "../../../../lib/download";
import DrillDialog from "../DrillDialog.vue";
import { asApiError } from "./accountingApi";
import { cellText, exportName, fetchReport, LEDGER_API, type Query, type ReportKind, withQuery } from "./ledgerApi";
import PlainError from "./PlainError.vue";
import "../money/money.css";

/**
 * 四張報表共用的外框：篩選條件（各頁自己的欄位放在 `filters` 插槽）、「匯出 Excel」「匯出 PDF」、
 * 報表名稱與期間、表格與追查。欄名、哪一欄是金額、每列的樣式（段落、小計、合計）都由後端給；
 * 有追查條件的數字可以點，打開組成它的傳票。`query` 是目前套用的條件，變了就重新讀取；匯出也用同一組條件。
 * 各頁另外的下載按鈕放在 `exports` 插槽，用插槽給的 `download(url, 檔名)` 下載，錯誤訊息和匯出共用一處。
 */
const props = defineProps<{ kind: ReportKind; query: Query }>();
const emit = defineEmits<{ apply: [] }>();

const data = shallowRef<ReportOut | null>(null);
const error = ref<ApiError | null>(null);
const loading = ref(false);
const exportError = ref("");
const drill = shallowRef<ReportDrill[] | null>(null);
const drillTitle = ref("");
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  error.value = null;
  try {
    const res = await fetchReport(props.kind, props.query);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      error.value = asApiError(err, "讀不到報表，請稍後再試。");
    }
  } finally {
    if (mine === seq) loading.value = false;
  }
}

watch(
  () => [props.kind, JSON.stringify(props.query)],
  () => void load(),
  { immediate: true },
);

async function download(url: string, name: string): Promise<void> {
  exportError.value = "";
  exportError.value = (await downloadFile(url, name)) ?? "";
}

function exportAs(format: "xlsx" | "pdf"): Promise<void> {
  return download(withQuery(LEDGER_API.report(props.kind), props.query, format), exportName(data.value?.title ?? "", data.value?.period_label ?? "", format));
}

function openDrill(row: ReportRow, key: string, label: string): void {
  const d = row.drills?.[key];
  if (!d?.length) return;
  drillTitle.value = `${row.label}（${label}）由哪些傳票組成`;
  drill.value = d;
}

const cellId = (row: ReportRow, key: string) => `report-cell-${row.key}-${key}`;
</script>

<template>
  <section class="ppage__section rpt">
    <form class="ppage__inline rpt__filters" novalidate data-testid="report-filters" @submit.prevent="emit('apply')">
      <slot name="filters" />
      <button type="submit" class="btn" :disabled="loading">查詢</button>
    </form>
    <div class="rpt__exports">
      <button type="button" class="btn btn--sm" data-testid="report-xlsx" @click="exportAs('xlsx')">匯出 Excel</button>
      <button type="button" class="btn btn--sm" data-testid="report-pdf" @click="exportAs('pdf')">匯出 PDF</button>
      <slot name="exports" :download="download" />
    </div>
    <p v-if="exportError" class="ppage__error" role="alert" data-testid="report-export-error">{{ exportError }}</p>
    <PlainError :error="error" testid="report-error" />
    <p v-if="data && data.balanced === false" class="rpt__unbalanced" role="alert" data-testid="report-unbalanced">試算不平衡，這是系統錯誤，請聯絡我們</p>
    <p v-if="data && data.check && data.check.balanced === false" class="rpt__unbalanced" role="alert" data-testid="report-check-unbalanced">
      資產（{{ cellText(data.check.assets, true) }} 元）不等於負債加權益（{{ cellText(data.check.liabilities_equity, true) }} 元），這是系統錯誤，請聯絡我們
    </p>
    <template v-if="data">
      <h2 class="ppage__section-title" data-testid="report-title">
        {{ data.title }}<span v-if="data.period_label" class="rpt__period">{{ data.period_label }}</span>
      </h2>
      <p v-if="data.rows.length === 0" class="ppage__empty" data-testid="report-empty">這段期間沒有資料。</p>
      <div v-else class="money-table-wrap">
        <table class="money-table rpt__table" data-testid="report-table">
          <thead>
            <tr>
              <th v-for="c in data.columns" :key="c.key" scope="col" :class="{ num: c.numeric }">{{ c.label }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in data.rows" :key="r.key" :class="`is-${r.kind}`" :data-testid="`report-row-${r.key}`">
              <template v-for="c in data.columns" :key="c.key">
                <th v-if="c.key === 'label'" scope="row" :style="{ paddingLeft: `${8 + r.level * 16}px` }">{{ r.label }}</th>
                <td v-else :class="{ num: c.numeric }" :data-testid="cellId(r, c.key)">
                  <button
                    v-if="r.drills?.[c.key]?.length && r.cells[c.key] !== null && r.cells[c.key] !== undefined"
                    type="button"
                    class="rpt__drill"
                    :title="`看組成「${r.label}」的傳票`"
                    @click="openDrill(r, c.key, c.label)"
                  >{{ cellText(r.cells[c.key], c.numeric) }}</button>
                  <template v-else>{{ cellText(r.cells[c.key], c.numeric) }}</template>
                </td>
              </template>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
    <DrillDialog :drills="drill" :title="drillTitle" @close="drill = null" />
  </section>
</template>

<style scoped src="../../../company/prod.css"></style>
<style scoped>
.rpt__filters {
  align-items: end;
}
.rpt__exports {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.rpt__period {
  margin-left: 10px;
  font-size: 0.9rem;
  font-weight: normal;
  color: var(--ink-dim);
}
.rpt__unbalanced {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--danger);
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--danger) 12%, transparent);
  color: var(--danger);
  font-weight: 600;
}
.rpt__table th,
.rpt__table td {
  text-align: left;
}
.rpt__table .num {
  text-align: right;
}
.rpt__table th[scope="row"] {
  text-align: left;
  font-weight: normal;
  white-space: normal;
}
.rpt__table .is-section th,
.rpt__table .is-subtotal th,
.rpt__table .is-subtotal td,
.rpt__table .is-total th,
.rpt__table .is-total td {
  font-weight: 600;
}
.rpt__table .is-total td,
.rpt__table .is-total th {
  border-top: 2px solid var(--line-strong);
}
.rpt__drill {
  padding: 0;
  border: 0;
  background: none;
  color: var(--accent);
  font: inherit;
  cursor: pointer;
  text-decoration: underline dotted;
}
.rpt__drill:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
</style>
