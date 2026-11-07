<script setup lang="ts">
import { ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../../api/client";
import type { CostAllocation, WoCostRow } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { docPath } from "../../shared/production/routes";
import { COST_PARTS, costPart, costTotal } from "./woCost";

/**
 * 成本結算第 3 步的工單成本表：每張工單的期初、本月投入（料、工、費、委外）、轉出、生產損失、期末。
 * 分攤說明（`allocation.notice`）顯示在表上方，轉為生產損失的說明（`notice`）列在表下方；
 * 點一列看組成那些數字的異動與單據（`query` 是試算用的工費，鑽取帶同樣的值）。
 */
interface Part { doc_kind?: string | null; doc_id?: string | null; doc_no?: string | null; doc_date?: string | null; label?: string | null; qty?: string | null; value_minor?: number | null }

const props = defineProps<{ rows: WoCostRow[]; allocation: CostAllocation | null; month: string; query?: string }>();

const open = ref<{ row: WoCostRow; parts: Part[] } | null>(null);
const error = ref("");
/** 每次點選加一；回應回來時已經點了別列（或收合）就丟掉，不讓慢的回應蓋掉後來的選擇。 */
let seq = 0;

async function toggle(row: WoCostRow): Promise<void> {
  const mine = ++seq;
  error.value = "";
  if (open.value?.row.work_order_id === row.work_order_id) {
    open.value = null;
    return;
  }
  try {
    const qs = props.query ? `?${props.query}` : "";
    const res = await get<{ moves?: Part[] }>(`/api/v1/costing/periods/${props.month}/work-orders/${encodeURIComponent(row.work_order_id)}${qs}`);
    if (mine === seq) open.value = { row, parts: res.moves ?? [] };
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  }
}
</script>

<template>
  <div class="wo-cost" data-testid="wo-cost">
    <h3>工單成本</h3>
    <p v-if="allocation?.notice" class="erp-void" role="status" data-testid="allocation-notice">{{ allocation.notice }}</p>
    <p v-if="!rows.length" class="ppage__empty">這個月沒有工單成本。</p>
    <div v-else class="wo-cost__scroll">
      <table class="erp-lines" data-testid="wo-cost-table">
        <thead>
          <tr>
            <th rowspan="2">工單</th>
            <th rowspan="2">期初</th>
            <th :colspan="COST_PARTS.length">本月投入</th>
            <th rowspan="2">轉出</th>
            <th rowspan="2">生產損失</th>
            <th rowspan="2">期末</th>
          </tr>
          <tr><th v-for="p in COST_PARTS" :key="p.key">{{ p.head }}</th></tr>
        </thead>
        <tbody>
          <tr
            v-for="r in rows"
            :key="r.work_order_id"
            class="wo-cost__row"
            tabindex="0"
            :data-testid="`wo-cost-row-${r.work_order_id}`"
            @click="toggle(r)"
            @keydown.enter="toggle(r)"
          >
            <td>{{ r.doc_no }} {{ r.item_name ?? "" }}<span v-if="Number(r.fg_qty) > 0" class="ppage__meta">　完工 {{ fmtQty(r.fg_qty ?? "") }}</span></td>
            <td class="num">{{ formatCents(costTotal(r.open)) }}</td>
            <td v-for="p in COST_PARTS" :key="p.key" class="num" :data-testid="`wo-cost-in-${p.key}`">{{ formatCents(costPart(r.in, p.key)) }}</td>
            <td class="num" data-testid="wo-cost-out">{{ formatCents(costTotal(r.out)) }}</td>
            <td class="num" data-testid="wo-cost-loss">{{ formatCents(r.loss_minor ?? 0) }}</td>
            <td class="num" data-testid="wo-cost-end">{{ formatCents(costTotal(r.end)) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <template v-for="r in rows" :key="`notice-${r.work_order_id}`">
      <p v-if="r.notice" class="erp-void" role="status" data-testid="wo-cost-notice">{{ r.notice }}</p>
    </template>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <div v-if="open" class="erp-void" data-testid="wo-cost-drill">
      <h3>{{ open.row.doc_no }}　成本組成</h3>
      <p v-if="!open.parts.length" class="ppage__empty">沒有組成資料。</p>
      <ul class="ppage__list">
        <li v-for="(m, i) in open.parts" :key="i" class="ppage__row" data-testid="wo-cost-part">
          <RouterLink v-if="m.doc_kind && m.doc_id && docPath(m.doc_kind, m.doc_id)" :to="docPath(m.doc_kind, m.doc_id)!" data-testid="wo-cost-doc">{{ m.doc_no }}</RouterLink>
          <span v-else>{{ m.doc_no ?? "" }}</span>
          <span class="ppage__meta">{{ m.doc_date ?? "" }} {{ m.label ?? "" }} {{ m.qty ? fmtQty(m.qty) : "" }} {{ typeof m.value_minor === "number" ? formatCents(m.value_minor) : "" }}</span>
        </li>
      </ul>
    </div>
  </div>
</template>

<style scoped>
.wo-cost {
  display: grid;
  gap: 8px;
}
.wo-cost__scroll {
  overflow-x: auto;
}
.wo-cost__row {
  cursor: pointer;
}
</style>
<style scoped src="../../company/prod.css"></style>
