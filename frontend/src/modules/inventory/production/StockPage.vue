<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../../api/client";
import { authErrorMessage } from "../../../lib/authErrors";
import PageHead from "../../shared/PageHead.vue";
import { fmtQty } from "../../shared/production/qty";
import { useErpFlags } from "../../shared/production/useErpFlags";

/** 庫存現況：在庫、已承諾、可賣；數字連到該商品的存貨明細帳。 */
interface Balance { item_id: string; code: string; name: string; unit: string; warehouse_id: string; warehouse_name: string; on_hand: string; committed: string; available: string }
interface Pending {
  negative: { item_id: string; item_name?: string; name?: string; warehouse_id?: string; warehouse_name?: string; lot_id?: string | null; lot_no?: string | null; on_hand?: string }[];
  expiring_lots: { item_id: string; item_name?: string; name?: string; lot_no?: string; expiry_date?: string; qty?: string }[];
  below_reorder: { item_id: string; item_name?: string; name?: string; available?: string; reorder_point?: string }[];
}

const flags = useErpFlags();
const rows = ref<Balance[]>([]);
const cursor = ref<string | null>(null);
const pending = ref<Pending | null>(null);
const warehouse = ref("");
const q = ref("");
const loading = ref(false);
const error = ref("");
let seq = 0;

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  error.value = "";
  const p = new URLSearchParams();
  if (warehouse.value) p.set("warehouse_id", warehouse.value);
  if (q.value.trim()) p.set("q", q.value.trim());
  if (more && cursor.value) p.set("cursor", cursor.value);
  p.set("limit", "50");
  try {
    const res = await get<{ items: Balance[]; next_cursor?: string | null }>(`/api/v1/inventory/balances?${p.toString()}`);
    if (mine !== seq) return;
    rows.value = more ? [...rows.value, ...res.items] : res.items;
    cursor.value = res.next_cursor ?? null;
  } catch (err) {
    if (mine === seq) error.value = authErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

async function loadPending(): Promise<void> {
  try {
    pending.value = await get<Pending>("/api/v1/inventory/pending");
  } catch {
    pending.value = null;
  }
}

const ledger = (r: Balance): string => `/erp/inventory/ledger?item_id=${encodeURIComponent(r.item_id)}&warehouse_id=${encodeURIComponent(r.warehouse_id)}`;
const nm = (x: { item_name?: string; name?: string }): string => x.item_name ?? x.name ?? "";
/** 負庫存以商品、倉庫、批號區分（同一商品在同一倉可能有好幾個批號是負的）。 */
const negKey = (n: Pending["negative"][number]): string => [n.item_id, n.warehouse_id ?? n.warehouse_name ?? "", n.lot_id ?? n.lot_no ?? ""].join("|");
const hasPending = (p: Pending | null): boolean => !!p && (p.negative.length > 0 || p.expiring_lots.length > 0 || p.below_reorder.length > 0);

onMounted(() => {
  void load();
  void loadPending();
});
</script>

<template>
  <div class="ppage" data-testid="page-stock">
    <PageHead code="STK" title="庫存現況" lead="在庫是實際放在倉庫的數量，已承諾是已確認訂單還沒出的數量，可賣是兩者相減。" />
    <section v-if="hasPending(pending)" class="ppage__section" data-testid="stock-pending">
      <h2 class="ppage__section-title">需要處理</h2>
      <div v-if="pending!.negative.length">
        <h3>負庫存</h3>
        <ul class="ppage__list">
          <li v-for="n in pending!.negative" :key="negKey(n)" class="ppage__row" data-testid="stock-negative">{{ nm(n) }}　{{ n.warehouse_name }}<template v-if="n.lot_no">　批號 {{ n.lot_no }}</template>　在庫 {{ fmtQty(n.on_hand ?? "") }}</li>
        </ul>
      </div>
      <div v-if="pending!.expiring_lots.length">
        <h3>30 天內到期</h3>
        <ul class="ppage__list">
          <li v-for="n in pending!.expiring_lots" :key="`${n.item_id}-${n.lot_no}`" class="ppage__row">{{ nm(n) }}　批號 {{ n.lot_no }}　{{ n.expiry_date }} 到期　剩 {{ fmtQty(n.qty ?? "") }}</li>
        </ul>
      </div>
      <div v-if="pending!.below_reorder.length">
        <h3>低於再訂購點</h3>
        <ul class="ppage__list">
          <li v-for="n in pending!.below_reorder" :key="n.item_id" class="ppage__row">{{ nm(n) }}　可賣 {{ fmtQty(n.available ?? "") }}，再訂購點 {{ fmtQty(n.reorder_point ?? "") }}</li>
        </ul>
        <RouterLink to="/erp/purchasing/replenishment">看補貨建議</RouterLink>
      </div>
    </section>
    <section class="ppage__section">
      <form class="ppage__form" novalidate role="search" @submit.prevent="load()">
        <label v-if="flags.multiWarehouse.value" class="field">
          <span class="field__label">倉庫</span>
          <select v-model="warehouse" data-testid="stock-warehouse" @change="load()">
            <option value="">全部倉庫</option>
            <option v-for="w in flags.warehouses.value" :key="w.id" :value="w.id">{{ w.name }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">搜尋商品</span>
          <input v-model="q" type="search" maxlength="100" placeholder="編號、條碼或名稱" data-testid="stock-q" />
        </label>
        <button type="submit" class="btn">搜尋</button>
      </form>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loading && rows.length === 0" class="ppage__empty">沒有符合的庫存。</p>
      <table v-if="rows.length" class="erp-lines" data-testid="stock-table">
        <thead>
          <tr><th>商品</th><th v-if="flags.multiWarehouse.value">倉庫</th><th>在庫</th><th>已承諾</th><th>可賣</th></tr>
        </thead>
        <tbody>
          <tr v-for="r in rows" :key="`${r.item_id}-${r.warehouse_id}`" data-testid="stock-row">
            <td>{{ r.code }} {{ r.name }}</td>
            <td v-if="flags.multiWarehouse.value">{{ r.warehouse_name }}</td>
            <td><RouterLink :to="ledger(r)" data-testid="stock-on_hand">{{ fmtQty(r.on_hand) }}</RouterLink></td>
            <td><span data-testid="stock-committed">{{ fmtQty(r.committed) }}</span></td>
            <td><span data-testid="stock-available">{{ fmtQty(r.available) }}</span></td>
          </tr>
        </tbody>
      </table>
      <button v-if="cursor" type="button" class="btn" :disabled="loading" @click="load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
