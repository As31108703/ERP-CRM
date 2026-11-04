<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../../api/client";
import type { Page } from "../../../api/types";
import { authErrorMessage } from "../../../lib/authErrors";
import { formatCents } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { isQty } from "../../shared/production/qty";

/** 補貨建議：勾選要補的商品、改數量，依供應商分組建立採購單草稿。 */
interface Sug { item_id: string; item_code?: string; item_name?: string; supplier_id: string | null; supplier_name?: string | null; qty: string; reason?: string; estimated_minor?: number }
interface Row extends Sug { pick: boolean; supplier: string }

const store = useWorkspaceStore();
const { can } = usePermissions();
const rows = ref<Row[]>([]);
const suppliers = ref<{ id: string; name: string }[]>([]);
const loadError = ref("");
const error = ref("");
const done = ref<{ firstId: string; orders: number } | null>(null);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const res = await get<{ items: Sug[] } | Sug[]>("/api/v1/purchasing/replenishment");
    const items = Array.isArray(res) ? res : res.items;
    rows.value = items.map((s) => ({ ...s, pick: true, supplier: s.supplier_id ?? "" }));
  } catch (err) {
    loadError.value = authErrorMessage(err);
  }
  if (rows.value.some((r) => !r.supplier_id)) {
    try {
      suppliers.value = (await get<Page<{ id: string; name: string }>>("/api/v1/purchasing/suppliers?limit=200")).items;
    } catch {
      suppliers.value = [];
    }
  }
}

const groups = computed(() => new Set(rows.value.filter((r) => r.pick && r.supplier).map((r) => r.supplier)).size);

async function create(): Promise<void> {
  error.value = "";
  const chosen = rows.value.filter((r) => r.pick);
  if (!chosen.length) {
    error.value = "請至少勾選一項。";
    return;
  }
  for (const r of chosen) {
    if (!r.supplier) {
      error.value = `「${r.item_name ?? r.item_id}」還沒有供應商，請先選一家。`;
      return;
    }
    if (!isQty(r.qty, true)) {
      error.value = `「${r.item_name ?? r.item_id}」的數量要是大於 0 的數字。`;
      return;
    }
  }
  const orders = groups.value;
  const res = await store.run<{ result: string | null }>("POST", "/api/v1/purchasing/replenishment/create-orders", { lines: chosen.map((r) => ({ item_id: r.item_id, supplier_id: r.supplier, qty: r.qty })) }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  done.value = { firstId: res.result ?? "", orders };
  await load();
}
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-replenish">
    <PageHead code="RPL" title="補貨建議" lead="可賣量加上還沒到貨的採購量低於再訂購點的商品。勾選後會依供應商分組，各建立一張採購單草稿。" />
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-else-if="rows.length === 0" class="ppage__empty">目前沒有需要補貨的商品。</p>
      <ul class="ppage__list">
        <li v-for="(r, i) in rows" :key="r.item_id" class="ppage__row" data-testid="replenish-row">
          <label class="ppage__check"><input v-model="r.pick" type="checkbox" :data-testid="`replenish-pick-${i}`" :aria-label="`補 ${r.item_name ?? r.item_id}`" /> {{ r.item_code }} {{ r.item_name }}</label>
          <span class="ppage__meta">{{ r.reason }}<template v-if="r.estimated_minor !== undefined">　預估 {{ formatCents(r.estimated_minor) }}</template></span>
          <input v-model="r.qty" type="text" inputmode="decimal" :aria-label="`${r.item_name ?? ''} 數量`" :data-testid="`replenish-qty-${i}`" />
          <span v-if="r.supplier_id" class="ppage__meta">{{ r.supplier_name }}</span>
          <select v-else v-model="r.supplier" :data-testid="`replenish-supplier-${i}`" aria-label="供應商">
            <option value="">（選供應商）</option>
            <option v-for="s in suppliers" :key="s.id" :value="s.id">{{ s.name }}</option>
          </select>
        </li>
      </ul>
      <p v-if="error" class="ppage__error" role="alert" data-testid="replenish-error">{{ error }}</p>
      <div v-if="can('purchasing:write') && rows.length" class="ppage__actions">
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="replenish-create" @click="create">建立採購單草稿（{{ groups }} 家供應商）</button>
      </div>
      <p v-if="done" class="ppage__meta" role="status" data-testid="replenish-done">
        已依 {{ done.orders }} 家供應商建立採購單草稿。<RouterLink v-if="done.firstId" :to="`/erp/purchasing/orders/${encodeURIComponent(done.firstId)}`">打開第一張</RouterLink>
      </p>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
