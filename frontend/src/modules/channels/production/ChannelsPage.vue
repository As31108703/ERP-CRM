<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { get } from "../../../api/client";
import type { ChnAccount, ChnOrder } from "../../../api/types";
import { usePermissions } from "../../company/production";
import { taipeiTime, yuan } from "../../einvoice/production/api";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import "../../shared/production/erp.css";
import AttentionList from "./AttentionList.vue";
import ChannelCard from "./ChannelCard.vue";
import { CHN_API, connectPath, fetchAccounts, fetchOrders, orderPath } from "./channelsApi";
import UploadDropZone from "./UploadDropZone.vue";

/**
 * 通路頁（`/erp/channels`）：上方每個通路帳號一張卡片，中間是「上傳平台報表」拖放區（有
 * `channels:write` 才有），下方分頁「訂單」「待處理」（`?tab=attention`）。背景工作程序暫停時
 * 顯示提示。名稱、狀態與待處理說明全部照後端。
 */
const route = useRoute();
const router = useRouter();
const { can, canOpen } = usePermissions();

const accounts = ref<ChnAccount[]>([]);
const accountsLoaded = ref(false);
const accountsError = ref("");
const attentionTotal = ref<number | null>(null);

type Tab = "orders" | "attention";
const tab = computed<Tab>(() => (route.query.tab === "attention" ? "attention" : "orders"));
/** 待處理只看某個賣場（卡片上的「需要處理 N 筆」）；沒有時看全部。 */
const accountFilter = computed(() => (typeof route.query.account === "string" && route.query.account ? route.query.account : null));
function setTab(next: Tab, account: string | null = null): void {
  void router.replace({ query: { ...route.query, tab: next === "orders" ? undefined : next, account: next === "attention" && account ? account : undefined } });
}

async function loadAccounts(): Promise<void> {
  accountsError.value = "";
  try {
    accounts.value = await fetchAccounts();
  } catch (err) {
    accountsError.value = erpErrorMessage(err);
  } finally {
    accountsLoaded.value = true;
  }
}

async function loadCount(): Promise<void> {
  try {
    const res = await get<{ total?: number }>(CHN_API.attentionCount);
    attentionTotal.value = typeof res.total === "number" ? res.total : null;
  } catch {
    attentionTotal.value = null;
  }
}

// ---- 訂單分頁 ----
const orders = ref<ChnOrder[]>([]);
const nextCursor = ref<string | null>(null);
const ordersLoaded = ref(false);
const ordersError = ref("");
const moreBusy = ref(false);
let generation = 0;

async function loadOrders(): Promise<void> {
  const mine = ++generation;
  ordersError.value = "";
  try {
    const page = await fetchOrders();
    if (mine !== generation) return;
    orders.value = page.items;
    nextCursor.value = page.next_cursor;
  } catch (err) {
    if (mine === generation) ordersError.value = erpErrorMessage(err);
  } finally {
    if (mine === generation) ordersLoaded.value = true;
  }
}

async function moreOrders(): Promise<void> {
  if (!nextCursor.value || moreBusy.value) return;
  const mine = generation;
  moreBusy.value = true;
  try {
    const page = await fetchOrders({ cursor: nextCursor.value });
    if (mine !== generation) return;
    orders.value = [...orders.value, ...page.items];
    nextCursor.value = page.next_cursor;
  } catch (err) {
    if (mine === generation) ordersError.value = erpErrorMessage(err);
  } finally {
    moreBusy.value = false;
  }
}

/** 匯入完成或處理完待處理：卡片、計數與目前的分頁一起更新。 */
async function refreshAll(): Promise<void> {
  await Promise.all([loadAccounts(), loadCount(), tab.value === "orders" ? loadOrders() : Promise.resolve()]);
}

watch(tab, (t) => {
  if (t === "orders") void loadOrders();
});

onMounted(() => {
  void loadAccounts();
  void loadCount();
  if (tab.value === "orders") void loadOrders();
});
</script>

<template>
  <div class="ppage" data-testid="page-channels">
    <PageHead code="CHN" title="通路" lead="各平台賣場的訂單集中在這裡：上傳平台報表，系統自動建立銷售訂單；對不上的列在「待處理」。">
      <RouterLink v-if="canOpen('erp-channel-connect')" :to="connectPath()" class="btn btn--primary" data-testid="channels-connect">新增通路</RouterLink>
    </PageHead>
    <WorkerBanner message="背景同步暫停中，請聯絡系統管理員。" />

    <section class="ppage__section">
      <p v-if="accountsError" class="ppage__error" role="alert">{{ accountsError }}</p>
      <p v-else-if="!accountsLoaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!accounts.length" class="ppage__empty" data-testid="channels-empty">還沒有任何通路帳號。按「新增通路」連接第一個賣場。</p>
      <div v-else class="chn-cards" data-testid="channel-cards">
        <ChannelCard v-for="a in accounts" :key="a.channel_account_id" :account="a" @attention="(id) => setTab('attention', id)" @changed="loadAccounts" />
      </div>
    </section>

    <UploadDropZone v-if="can('channels:write')" @imported="refreshAll" />

    <section class="ppage__section">
      <!-- 切換清單的一般按鈕（aria-pressed 表示目前顯示哪一個），不是 ARIA 分頁元件 -->
      <div class="chn-tabs" role="group" aria-label="切換清單">
        <button type="button" class="btn btn--sm" :class="{ 'btn--primary': tab === 'orders' }" :aria-pressed="tab === 'orders'" data-testid="channels-tab-orders" @click="setTab('orders')">訂單</button>
        <button type="button" class="btn btn--sm" :class="{ 'btn--primary': tab === 'attention' }" :aria-pressed="tab === 'attention'" data-testid="channels-tab-attention" @click="setTab('attention')">
          待處理{{ attentionTotal ? `（${attentionTotal}）` : "" }}
        </button>
      </div>

      <AttentionList v-if="tab === 'attention'" :account-id="accountFilter" @changed="refreshAll" @show-all="setTab('attention')" />
      <div v-else data-testid="channels-orders">
        <p v-if="ordersError" class="ppage__error" role="alert">{{ ordersError }}</p>
        <p v-else-if="!ordersLoaded" class="ppage__meta" role="status">讀取中…</p>
        <p v-else-if="!orders.length" class="ppage__empty">還沒有平台訂單。</p>
        <ul class="ppage__list">
          <li v-for="o in orders" :key="o.id" class="ppage__row" :data-testid="`order-${o.id}`">
            <div class="ppage__main">
              <span class="ppage__name"><RouterLink :to="orderPath(o.id)">{{ o.external_order_id }}</RouterLink></span>
              <span class="ppage__meta">
                {{ o.account_label ?? "" }}・{{ o.status_label }}<template v-if="o.placed_at">・{{ taipeiTime(o.placed_at) }}</template><template v-if="o.order_total !== null">・{{ yuan(o.order_total) }} 元</template>
              </span>
              <span v-if="o.attention_text" class="ppage__meta chn-warn">需要處理：{{ o.attention_text.problem }}</span>
            </div>
            <span v-if="o.sales_order" class="ppage__meta">銷售訂單 {{ o.sales_order.doc_no ?? "" }}</span>
          </li>
        </ul>
        <button v-if="nextCursor" type="button" class="btn btn--sm ppage__more" :disabled="moreBusy" data-testid="orders-more" @click="moreOrders">載入更多</button>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-cards {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px;
}
.chn-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.chn-warn {
  color: var(--warn, var(--danger));
}
@media (max-width: 760px) {
  .chn-cards {
    grid-template-columns: 1fr;
  }
}
</style>
