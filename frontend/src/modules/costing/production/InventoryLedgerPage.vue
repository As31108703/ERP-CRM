<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { get } from "../../../api/client";
import type { ItemOut } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { formatCents } from "../../../lib/twd";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { fmtQty } from "../../shared/production/qty";
import { docPath } from "../../shared/production/routes";
import { useErpFlags } from "../../shared/production/useErpFlags";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { fetchLedger, ledgerQuery, openingRows, type LedgerData } from "./ledger";

/** 存貨明細帳：某項商品（或某類商品）在某段期間的每一筆進出與結存。`?item_id=&warehouse_id=` 由庫存現況連進來。 */
const route = useRoute();
const flags = useErpFlags();
const q = reactive({
  item_id: String(route.query.item_id ?? ""),
  warehouse_id: String(route.query.warehouse_id ?? ""),
  item_type: String(route.query.item_type ?? ""),
  from: String(route.query.from ?? ""),
  to: String(route.query.to ?? ""),
});
const itemText = ref("");
/** 商品種類篩選：選項與名稱來自後端；組合商品與服務沒有庫存，不列入。 */
const { options } = useErpOptions();
const typeOptions = computed(() => options.value.item_types.filter((o) => o.value !== "bundle" && o.value !== "service"));
const data = ref<LedgerData | null>(null);
const loading = ref(false);
const error = ref("");
let seq = 0;

const showAmount = computed(() => (data.value?.rows ?? []).some((r) => r.amount_minor !== undefined && r.amount_minor !== null));
const queryString = computed(() => ledgerQuery(q));
const printTo = computed(() => `/erp/inventory/ledger/print?${queryString.value}`);
async function exportXlsx(): Promise<void> {
  const msg = await downloadFile(`/api/v1/inventory/ledger?${ledgerQuery(q, "xlsx")}`, `存貨明細帳${itemText.value ? `_${itemText.value}` : ""}.xlsx`);
  if (msg) error.value = msg;
}

async function load(): Promise<void> {
  const mine = ++seq;
  error.value = "";
  if (!q.item_id && !q.item_type) {
    data.value = null;
    return;
  }
  loading.value = true;
  try {
    const res = await fetchLedger(q);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

function onItem(item: { id: string; text: string } | null): void {
  q.item_id = item?.id ?? "";
  itemText.value = item?.text ?? "";
}

watch(
  () => route.query,
  (now) => {
    q.item_id = String(now.item_id ?? "");
    q.warehouse_id = String(now.warehouse_id ?? "");
    q.item_type = String(now.item_type ?? "");
    q.from = String(now.from ?? "");
    q.to = String(now.to ?? "");
    void loadItemText().then(load);
  },
);

async function loadItemText(): Promise<void> {
  itemText.value = "";
  if (!q.item_id) return;
  try {
    const it = await get<ItemOut>(`/api/v1/inventory/items/${encodeURIComponent(q.item_id)}`);
    itemText.value = [it.code, it.name].filter(Boolean).join(" ");
  } catch {
    /* 查不到名稱不影響明細帳 */
  }
}

onMounted(async () => {
  await loadItemText();
  await load();
});
</script>

<template>
  <div class="ppage" data-testid="page-ledger">
    <PageHead code="LGR" title="存貨明細帳" lead="一項商品每一筆進出的紀錄與結存。進貨、出貨、調整都會出現在這裡，可以逐筆對帳。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate @submit.prevent="load">
        <label class="field"><span class="field__label">商品</span><ItemPicker :model-value="q.item_id || null" :text="itemText" @select="onItem" /></label>
        <label class="field">
          <span class="field__label">商品種類</span>
          <select v-model="q.item_type" data-testid="ledger-item-type">
            <option value="">全部商品</option>
            <option v-for="o in typeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
        <label v-if="flags.multiWarehouse.value" class="field">
          <span class="field__label">倉庫</span>
          <select v-model="q.warehouse_id" data-testid="ledger-warehouse">
            <option value="">全部倉庫</option>
            <option v-for="w in flags.warehouses.value" :key="w.id" :value="w.id">{{ w.name }}</option>
          </select>
        </label>
        <label class="field"><span class="field__label">從</span><input v-model="q.from" type="date" data-testid="ledger-from" /></label>
        <label class="field"><span class="field__label">到</span><input v-model="q.to" type="date" data-testid="ledger-to" /></label>
        <button type="submit" class="btn btn--primary" data-testid="ledger-search">查詢</button>
      </form>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!data && !loading" class="ppage__empty">請先選一項商品（或商品種類），再按查詢。</p>
      <template v-if="data">
        <div class="ppage__actions">
          <RouterLink :to="printTo" class="btn" data-testid="ledger-print">列印版面</RouterLink>
          <button type="button" class="btn" data-testid="ledger-xlsx" @click="exportXlsx">匯出 Excel</button>
        </div>
        <p v-if="!data.rows.length && !openingRows(data).some((o) => Number(o.qty) !== 0)" class="ppage__empty">這段期間沒有進出紀錄。</p>
        <table v-else class="erp-lines" data-testid="ledger-table">
          <thead>
            <tr><th>日期</th><th>單號</th><th>摘要</th><th>入庫</th><th>出庫</th><th>結存</th><th v-if="showAmount">金額</th></tr>
          </thead>
          <tbody>
            <tr v-for="o in openingRows(data)" :key="o.key" data-testid="ledger-opening"><td colspan="5">{{ o.label }}</td><td>{{ fmtQty(o.qty) }}</td><td v-if="showAmount"></td></tr>
            <tr v-for="(r, i) in data.rows" :key="i" data-testid="ledger-row">
              <td>{{ r.date }}</td>
              <td><RouterLink v-if="r.doc_kind && r.doc_id && docPath(r.doc_kind, r.doc_id)" :to="docPath(r.doc_kind, r.doc_id)!">{{ r.doc_no }}</RouterLink><template v-else>{{ r.doc_no }}</template></td>
              <td>{{ r.summary }}</td>
              <td>{{ r.in_qty ? fmtQty(r.in_qty) : "" }}</td>
              <td>{{ r.out_qty ? fmtQty(r.out_qty) : "" }}</td>
              <td data-testid="ledger-balance">{{ fmtQty(r.balance_qty) }}</td>
              <td v-if="showAmount">{{ r.amount_minor !== undefined && r.amount_minor !== null ? formatCents(r.amount_minor) : "" }}</td>
            </tr>
          </tbody>
        </table>
      </template>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
