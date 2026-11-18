<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../../api/client";
import type { EinvStatusView } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchBySource, fetchResponsibility, invoicePath } from "./api";

/**
 * 單據（出貨單、訂單）上的電子發票：每張發票的號碼與狀態（後端的 `status_label`），點號碼到發票明細。
 * 這張單據沒有發票、而且訂單的 `invoice_by` 不是 `merchant`（通路開立）時，顯示後端的 `issuer_label`
 * （例如「由momo開立，不需要你開」）。通路帳號取自訂單；出貨單只知道訂單 id 時先讀訂單。
 * 公司沒有啟用電子發票模組、或沒有 `einvoice:read` 時不顯示。
 */
const props = defineProps<{
  sourceKind: string;
  sourceId: string;
  /** 單據的 `invoice_by`（`merchant` 是自己開）。 */
  invoiceBy?: string | null;
  /** 訂單的通路帳號；沒給時用 `orderId` 讀訂單。 */
  channelAccountId?: string | null;
  orderId?: string | null;
  /** 通路責任的判斷時間（訂單日期）；沒給時是現在。 */
  at?: string | null;
  /** 沒有發票、也不是通路開立時整塊不顯示（例如訂單：發票通常開在出貨單上）。 */
  hideEmpty?: boolean;
}>();

const store = useWorkspaceStore();
const enabled = computed(() => {
  const view = store.companyView;
  return Boolean(view?.modules.includes("einvoice") && view.permissions.includes("einvoice:read"));
});

const items = ref<EinvStatusView[]>([]);
const issuer = ref<string | null>(null);
const loaded = ref(false);
const error = ref("");
let seq = 0;

async function channelOf(): Promise<{ id: string | null; at: string | null }> {
  if (props.channelAccountId) return { id: props.channelAccountId, at: props.at ?? null };
  if (!props.orderId) return { id: null, at: null };
  const order = await get<{ channel_account_id?: string | null; doc_date?: string | null }>(`/api/v1/sales/sales-orders/${encodeURIComponent(props.orderId)}`);
  return { id: order.channel_account_id ?? null, at: props.at ?? order.doc_date ?? null };
}

async function load(): Promise<void> {
  if (!enabled.value || !props.sourceId) return;
  const mine = ++seq;
  error.value = "";
  issuer.value = null;
  try {
    const views = await fetchBySource(props.sourceKind, props.sourceId);
    if (mine !== seq) return;
    items.value = views;
    if (!views.length && props.invoiceBy && props.invoiceBy !== "merchant") {
      const channel = await channelOf();
      if (channel.id) {
        const res = await fetchResponsibility(channel.id, channel.at);
        if (mine === seq) issuer.value = res.issuer_label;
      }
    }
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  } finally {
    if (mine === seq) loaded.value = true;
  }
}

watch(() => [props.sourceKind, props.sourceId, props.invoiceBy, props.channelAccountId, props.orderId, enabled.value], () => void load());
onMounted(() => void load());
</script>

<template>
  <section v-if="enabled && loaded && (items.length || issuer || error || !hideEmpty)" class="einv-panel" data-testid="invoice-panel">
    <h3 class="einv-panel__title">電子發票</h3>
    <p v-if="error" class="ppage__error" role="alert" data-testid="invoice-panel-error">{{ error }}</p>
    <ul v-else-if="items.length" class="einv-panel__list">
      <li v-for="(v, i) in items" :key="v.invoice_id ?? i" data-testid="invoice-panel-item">
        <RouterLink v-if="v.invoice_id" :to="invoicePath(v.invoice_id)" data-testid="invoice-panel-number">{{ v.number ?? "尚未配號" }}</RouterLink>
        <span v-else>{{ v.number ?? "尚未配號" }}</span>
        <span class="einv-panel__status" data-testid="invoice-panel-status">{{ v.status_label }}</span>
        <span v-if="v.issued_on" class="einv-panel__meta">{{ v.issued_on }}</span>
      </li>
    </ul>
    <p v-else-if="issuer" class="einv-panel__meta" data-testid="invoice-panel-issuer">{{ issuer }}</p>
    <p v-else class="einv-panel__meta" data-testid="invoice-panel-none">這張單據還沒有發票。</p>
  </section>
</template>

<style scoped>
.einv-panel {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.einv-panel__title {
  margin: 0;
  font-size: 0.95rem;
}
.einv-panel__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.einv-panel__list li {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  align-items: baseline;
}
.einv-panel__status {
  padding: 1px 6px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  font-size: 0.82rem;
}
.einv-panel__meta {
  margin: 0;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.ppage__error {
  margin: 0;
  padding: 8px 12px;
  border-left: 3px solid var(--danger);
}
</style>
