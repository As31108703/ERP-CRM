<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { ChannelAccountOut, PayoutListItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PayoutUploadWizard from "../../settlement_inbox/PayoutUploadWizard.vue";
import PageHead from "../../shared/PageHead.vue";
import { type AccOption, asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { fetchChannelAccounts, fetchPayouts, fetchPayoutStatuses } from "./components/reconApi";
import { yuan } from "./components/voucherApi";

/**
 * 撥款對帳：各通路寫入的撥款資料（平台撥款報表、月結對帳單）。狀態文字是後端的 `status_label`；
 * 狀態篩選的選項來自 `/erp/options` 的 `payout_statuses`，沒給就不顯示。
 * 有 `recon:write` 而且公司啟用平台撥款報表進件（`settlement_inbox`）時，頂端是「上傳撥款報表」
 * （SP5 Task 16），匯入完成後重新讀清單。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const canUpload = computed(() => can("recon:write") && store.companyView?.modules.includes("settlement_inbox") === true);
const channels = shallowRef<ChannelAccountOut[]>([]);
const statuses = shallowRef<AccOption[]>([]);
const channel = ref("");
const status = ref("");
const items = shallowRef<PayoutListItem[]>([]);
const loaded = ref(false);
const error = ref<ApiError | null>(null);
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  error.value = null;
  try {
    const list = await fetchPayouts(channel.value, status.value);
    if (mine === seq) items.value = list;
  } catch (err) {
    if (mine === seq) error.value = asApiError(err, "讀不到撥款資料，請稍後再試。");
  } finally {
    if (mine === seq) loaded.value = true;
  }
}

onMounted(() => {
  void load();
  fetchChannelAccounts()
    .then((c) => (channels.value = c))
    .catch(() => (channels.value = []));
  fetchPayoutStatuses()
    .then((s) => (statuses.value = s))
    .catch(() => (statuses.value = []));
});

const period = (p: PayoutListItem) => `${p.period_from} ～ ${p.period_to}`;
</script>

<template>
  <div class="ppage" data-testid="page-payouts">
    <PageHead code="PO" title="撥款對帳" lead="平台的撥款資料：每一筆訂單對到出貨時記的應收，看過說明再確認入帳。" />
    <PayoutUploadWizard v-if="canUpload" @imported="load" />
    <section class="ppage__section">
      <form class="ppage__inline" novalidate @submit.prevent="load">
        <label v-if="channels.length" class="field">
          <span class="field__label">通路帳號</span>
          <select v-model="channel" data-testid="payouts-channel" @change="load">
            <option value="">全部</option>
            <option v-for="c in channels" :key="c.id" :value="c.id">{{ c.display_name }}</option>
          </select>
        </label>
        <label v-if="statuses.length" class="field">
          <span class="field__label">狀態</span>
          <select v-model="status" data-testid="payouts-status" @change="load">
            <option value="">全部</option>
            <option v-for="o in statuses" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
      </form>
      <PlainError :error="error" testid="payouts-error" />
      <LoadingNote v-if="!loaded" testid="payouts-loading" />
      <p v-if="loaded && !error && !items.length" class="ppage__empty">沒有撥款資料。</p>
      <ul class="ppage__list" data-testid="payouts-list">
        <li v-for="p in items" :key="p.id" class="ppage__row" :data-testid="`payout-row-${p.id}`">
          <div class="ppage__main">
            <RouterLink :to="`/erp/accounting/payouts/${encodeURIComponent(p.id)}`" class="ppage__name">{{ p.channel_name }} · {{ p.kind_label }} {{ p.statement_key }}</RouterLink>
            <span class="ppage__meta">
              {{ period(p) }}<template v-if="p.payout_date"> · 撥款日 {{ p.payout_date }}</template> · 淨額 <span class="num">{{ yuan(p.net_amount) }}</span> 元 · {{ p.status_label }}
            </span>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
