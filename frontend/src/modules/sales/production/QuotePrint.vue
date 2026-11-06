<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import type { DocOut } from "../../../api/types";
import { formatCents, formatTwd } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { getDoc } from "../../shared/production/docApi";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";

/** 報價單的列印版面：公司抬頭、統一編號、明細與合計；「列印／另存 PDF」呼叫瀏覽器的列印。 */
const route = useRoute();
const store = useWorkspaceStore();
const doc = ref<DocOut | null>(null);
const error = ref("");
const company = computed(() => store.companyView?.company ?? null);

onMounted(async () => {
  try {
    doc.value = await getDoc<DocOut>("/api/v1/sales/quotes", String(route.params.id));
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
});

type Line = Record<string, unknown>;
const lineText = (l: Line): string => [l.item_code, l.item_name].filter(Boolean).join(" ") || String(l.description ?? "");
/** 金額一律用後端算好的 `amount_minor`（已扣明細折扣與整張折扣分攤），前端不自己重算。 */
const amount = (l: Line): string => (typeof l.amount_minor === "number" ? formatCents(l.amount_minor) : "");
const discount = (l: Line): string => {
  const parts: string[] = [];
  if (l.discount_pct) parts.push(`${l.discount_pct}%`);
  if (typeof l.discount_minor === "number" && l.discount_minor > 0) parts.push(`折 ${formatCents(l.discount_minor)}`);
  return parts.join("、");
};
function money(n: unknown): string {
  const v = Number(n);
  return Number.isInteger(v) ? formatTwd(v) : `NT$ ${v.toFixed(2)}`;
}
function print(): void {
  window.print();
}
</script>

<template>
  <div class="qprint">
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <div class="qprint__bar">
      <button type="button" class="btn btn--primary" data-testid="quote-print-button" @click="print">列印／另存 PDF</button>
    </div>
    <article v-if="doc" class="qprint__sheet" data-testid="quote-print">
      <header>
        <h1>{{ company?.name }}</h1>
        <p>統一編號 {{ company?.tax_id }}</p>
        <h2>報價單</h2>
        <p>單號 {{ doc.doc_no }}　日期 {{ doc.doc_date }}<template v-if="doc.valid_until">　有效期限 {{ doc.valid_until }}</template></p>
        <p v-if="doc.customer_name">客戶 {{ doc.customer_name }}</p>
      </header>
      <table>
        <thead><tr><th>商品</th><th>數量</th><th>單價</th><th>折扣</th><th>金額</th></tr></thead>
        <tbody>
          <tr v-for="(l, i) in (doc.lines as Line[])" :key="i">
            <td>{{ lineText(l) }}</td>
            <td>{{ fmtQty(String(l.qty ?? "")) }}</td>
            <td>{{ formatCents(Number(l.unit_price_minor ?? 0)) }}</td>
            <td>{{ discount(l) }}</td>
            <td>{{ amount(l) }}</td>
          </tr>
        </tbody>
      </table>
      <footer v-if="doc.total !== undefined && doc.total !== null">
        <p v-if="doc.net !== undefined">未稅 {{ money(doc.net) }}　稅額 {{ money(doc.tax) }}</p>
        <p><strong>合計 {{ money(doc.total) }}</strong></p>
        <p v-if="doc.notes">備註 {{ doc.notes }}</p>
      </footer>
    </article>
  </div>
</template>

<style scoped>
.qprint { max-width: 820px; margin: 0 auto; padding: 16px; display: grid; gap: 12px; }
.qprint__sheet table { width: 100%; border-collapse: collapse; }
.qprint__sheet th, .qprint__sheet td { border-bottom: 1px solid var(--line); padding: 6px; text-align: left; }
@media print {
  .qprint__bar { display: none; }
  .qprint { padding: 0; }
}
</style>
