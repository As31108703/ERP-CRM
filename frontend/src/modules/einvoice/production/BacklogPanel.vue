<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import type { EinvBacklog } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, fetchBacklog, taipeiTime, yuan } from "./api";
import "./einvoice.css";

/**
 * 累積待送（§5.4）：啟用前累積的發票請求、暫停中的發票，以及還沒登錄發票的門市銷售單。
 * 可以逐筆勾選或全選後送出；發票請求與暫停的發票一起送（`POST /backlog/release {request_ids, invoice_ids}`），
 * 門市銷售單另外補登（`POST /backlog/store-sales {store_sale_ids}`）。能不能送出、補登照後端的
 * `actions {send_held, register_store_sales}`；請求種類與暫停原因照登 `kind_label`、`held_reason_label`。
 * 後端沒有給不能送出的原因，所以不能時只寫「目前不能送出」，不猜原因。
 * 三份清單都是空的時整塊不顯示。
 */
const store = useWorkspaceStore();

const data = ref<EinvBacklog | null>(null);
const loadError = ref("");
const error = ref("");
const notice = ref("");
const requests = ref<Set<number>>(new Set());
const invoices = ref<Set<string>>(new Set());
const sales = ref<Set<string>>(new Set());

const canSend = computed(() => data.value?.actions?.send_held === true);
const canRegister = computed(() => data.value?.actions?.register_store_sales === true);
const pendingRequests = computed(() => data.value?.pending_requests ?? []);
const heldInvoices = computed(() => data.value?.held_invoices ?? []);
const storeSales = computed(() => data.value?.store_sales ?? []);
const empty = computed(() => !pendingRequests.value.length && !heldInvoices.value.length && !storeSales.value.length);
const hasMore = computed(() => Boolean(data.value?.pending_requests_next_cursor || data.value?.held_invoices_next_cursor));

async function load(more = false): Promise<void> {
  loadError.value = "";
  try {
    const prev = data.value;
    const page = await fetchBacklog(more && prev ? { requests: prev.pending_requests_next_cursor, invoices: prev.held_invoices_next_cursor } : {});
    if (more && prev) {
      data.value = {
        ...page,
        pending_requests: prev.pending_requests_next_cursor ? [...prev.pending_requests, ...page.pending_requests] : prev.pending_requests,
        held_invoices: prev.held_invoices_next_cursor ? [...prev.held_invoices, ...page.held_invoices] : prev.held_invoices,
        pending_requests_next_cursor: prev.pending_requests_next_cursor ? page.pending_requests_next_cursor : null,
        held_invoices_next_cursor: prev.held_invoices_next_cursor ? page.held_invoices_next_cursor : null,
        store_sales: prev.store_sales,
      };
    } else {
      data.value = page;
      requests.value = new Set();
      invoices.value = new Set();
      sales.value = new Set();
    }
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

function toggle<T>(set: Set<T>, id: T, on: boolean): Set<T> {
  const next = new Set(set);
  if (on) next.add(id);
  else next.delete(id);
  return next;
}
const checked = (e: Event): boolean => (e.target as HTMLInputElement).checked;

const allRequests = computed(() => pendingRequests.value.length > 0 && pendingRequests.value.every((r) => requests.value.has(r.request_id)));
const allInvoices = computed(() => heldInvoices.value.length > 0 && heldInvoices.value.every((i) => invoices.value.has(i.invoice_id)));
const allSales = computed(() => storeSales.value.length > 0 && storeSales.value.every((s) => sales.value.has(s.store_sale_id)));
function selectAllRequests(on: boolean): void {
  requests.value = new Set(on ? pendingRequests.value.map((r) => r.request_id) : []);
}
function selectAllInvoices(on: boolean): void {
  invoices.value = new Set(on ? heldInvoices.value.map((i) => i.invoice_id) : []);
}
function selectAllSales(on: boolean): void {
  sales.value = new Set(on ? storeSales.value.map((s) => s.store_sale_id) : []);
}

const releaseCount = computed(() => requests.value.size + invoices.value.size);

async function release(): Promise<void> {
  if (store.busy || !releaseCount.value) return;
  error.value = "";
  notice.value = "";
  const body = { request_ids: [...requests.value], invoice_ids: [...invoices.value] };
  const res = await store.run("POST", EINV_API.backlogRelease, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  notice.value = `已送出 ${res.result ?? releaseCount.value} 筆。`;
  await load();
}

async function registerSales(): Promise<void> {
  if (store.busy || !sales.value.size) return;
  error.value = "";
  notice.value = "";
  const res = await store.run("POST", EINV_API.backlogStoreSales, { store_sale_ids: [...sales.value] }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  notice.value = `已補登 ${res.result ?? sales.value.size} 張門市銷售單的發票。`;
  await load();
}

onMounted(() => void load());
defineExpose({ reload: load });
</script>

<template>
  <section v-if="loadError || !empty || notice" class="ppage__section" data-testid="backlog-panel">
    <h2 class="ppage__section-title">啟用前累積的發票</h2>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="backlog-load-error">{{ loadError }}</p>
    <p v-if="!empty" class="ppage__meta">這些發票在電子發票啟用前（或暫停期間）就該開了，系統先幫你留著，沒有送出。勾選要送出的，可以一筆一筆送，也可以全選。</p>

    <template v-if="pendingRequests.length">
      <h3 class="einv-sub-title">等待開立的發票請求</h3>
      <label class="ppage__check"><input type="checkbox" :checked="allRequests" data-testid="backlog-requests-all" @change="selectAllRequests(checked($event))" />全選</label>
      <ul class="ppage__list" data-testid="backlog-requests">
        <li v-for="r in pendingRequests" :key="r.request_id" class="ppage__row">
          <label class="ppage__check">
            <input type="checkbox" :checked="requests.has(r.request_id)" :data-testid="`backlog-request-${r.request_id}`" @change="requests = toggle(requests, r.request_id, checked($event))" />
            <span>{{ r.source_doc_no ?? "（沒有單號）" }}</span>
            <span class="ppage__meta">{{ r.kind_label }}</span>
            <span v-if="r.total !== null" class="ppage__meta num">{{ yuan(r.total) }} 元</span>
            <span v-if="r.occurred_at" class="ppage__meta">{{ taipeiTime(r.occurred_at) }}</span>
          </label>
        </li>
      </ul>
    </template>

    <template v-if="heldInvoices.length">
      <h3 class="einv-sub-title">暫停中的發票</h3>
      <label class="ppage__check"><input type="checkbox" :checked="allInvoices" data-testid="backlog-invoices-all" @change="selectAllInvoices(checked($event))" />全選</label>
      <ul class="ppage__list" data-testid="backlog-invoices">
        <li v-for="i in heldInvoices" :key="i.invoice_id" class="ppage__row">
          <label class="ppage__check">
            <input type="checkbox" :checked="invoices.has(i.invoice_id)" :data-testid="`backlog-invoice-${i.invoice_id}`" @change="invoices = toggle(invoices, i.invoice_id, checked($event))" />
            <span>{{ i.source_doc_no ?? "（沒有單號）" }}</span>
            <span class="ppage__meta">{{ i.kind_label }}・{{ i.held_reason_label }}</span>
            <span class="ppage__meta num">{{ yuan(i.total_amount) }} 元</span>
          </label>
        </li>
      </ul>
    </template>

    <div v-if="pendingRequests.length || heldInvoices.length" class="ppage__actions">
      <button v-if="canSend" type="button" class="btn btn--primary" :disabled="store.busy || !releaseCount" data-testid="backlog-release" @click="release">送出勾選的 {{ releaseCount }} 筆</button>
      <p v-else class="ppage__meta" data-testid="backlog-cannot-send">目前不能送出。</p>
      <button v-if="hasMore" type="button" class="btn" data-testid="backlog-more" @click="load(true)">載入更多</button>
    </div>

    <template v-if="storeSales.length">
      <h3 class="einv-sub-title">還沒登錄發票的門市銷售單</h3>
      <p class="ppage__meta">這些門市銷售單在電子發票啟用前就匯入了，收銀機開的發票還沒算進營業稅。</p>
      <label class="ppage__check"><input type="checkbox" :checked="allSales" data-testid="backlog-sales-all" @change="selectAllSales(checked($event))" />全選</label>
      <ul class="ppage__list" data-testid="backlog-sales">
        <li v-for="s in storeSales" :key="s.store_sale_id" class="ppage__row">
          <label class="ppage__check">
            <input type="checkbox" :checked="sales.has(s.store_sale_id)" :data-testid="`backlog-sale-${s.store_sale_id}`" @change="sales = toggle(sales, s.store_sale_id, checked($event))" />
            <span>{{ s.doc_no }}</span>
            <span class="ppage__meta">{{ s.business_date }}・{{ s.invoice_count }} 張發票</span>
          </label>
        </li>
      </ul>
      <div class="ppage__actions">
        <button v-if="canRegister" type="button" class="btn btn--primary" :disabled="store.busy || !sales.size" data-testid="backlog-register-sales" @click="registerSales">補登勾選的 {{ sales.size }} 張</button>
        <p v-else class="ppage__meta" data-testid="backlog-cannot-register">目前不能補登。</p>
      </div>
    </template>

    <p v-if="notice" class="ppage__ok" role="status" data-testid="backlog-notice">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="backlog-error">{{ error }}</p>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-sub-title {
  margin: 12px 0 4px;
  font-size: 0.95rem;
}
.ppage__row .ppage__check {
  flex-wrap: wrap;
  gap: 4px 10px;
}
</style>
