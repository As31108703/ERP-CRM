<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ChnOrderDetail, ChnTimelineEntry } from "../../../api/types";
import { usePermissions } from "../../company/production";
import { taipeiTime, yuan } from "../../einvoice/production/api";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { docPath } from "../../shared/production/routes";
import "../../shared/production/erp.css";
import AttentionActions from "./AttentionActions.vue";
import AttentionText from "./AttentionText.vue";
import { CHANNELS_PATH, centsText, fetchOrder } from "./channelsApi";

/**
 * 平台訂單詳情（`/erp/channels/orders/:id`）：狀態（後端 `status_label`）、待處理三段說明與動作、
 * 買方與收件人（照後端遮蔽後的內容，沒有 `channels:write` 的角色只看到姓氏與電話末三碼）、品項、
 * 時間軸（修訂、出貨、貨態、發票、webhook，文字照後端），右側連到子專案 2 的銷售訂單。
 * 被其他待處理蓋住的「買方發票資訊不正確」（`attention_params.invoice_hint_invalid`）另外提醒。
 */
const route = useRoute();
const { can } = usePermissions();

const order = ref<ChnOrderDetail | null>(null);
const error = ref("");
const notice = ref("");
const id = computed(() => String(route.params.id ?? ""));

async function load(): Promise<void> {
  error.value = "";
  try {
    order.value = await fetchOrder(id.value);
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

/** 被目前的待處理蓋住、之後還會再提醒的發票資訊問題（錯誤代碼）。 */
const coveredHint = computed(() => {
  const v = order.value?.attention_params?.invoice_hint_invalid;
  return typeof v === "string" && v ? v : null;
});

/** 品項名稱（貨號問題時預先填進搜尋框）。 */
const firstName = computed(() => {
  const p = order.value?.attention_params ?? {};
  return typeof p.name === "string" ? p.name : undefined;
});

/** 時間軸的時間：出貨與發票只有日期（`YYYY-MM-DD`），其他是 ISO 時間。 */
function when(e: ChnTimelineEntry): string {
  return /^\d{4}-\d{2}-\d{2}$/.test(e.at) ? e.at : taipeiTime(e.at);
}

const salesLink = computed(() => {
  const so = order.value?.sales_order;
  return so && can("sales:read") ? docPath("sal_order", so.id) : null;
});

async function done(message: string): Promise<void> {
  await load();
  notice.value = message;
}

/** 版本不符（409／412）：重新讀取，取得最新的版本號；錯誤訊息留在動作區。 */
async function stale(): Promise<void> {
  notice.value = "";
  await load();
}

watch(id, () => void load());
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-channel-order">
    <PageHead code="CHN" :title="order ? `平台訂單 ${order.external_order_id}` : '平台訂單'" :lead="order ? `${order.account_label ?? ''}` : ''">
      <RouterLink :to="CHANNELS_PATH" class="btn btn--ghost">回通路頁</RouterLink>
    </PageHead>
    <p v-if="error" class="ppage__error" role="alert" data-testid="order-error">{{ error }}</p>
    <p v-else-if="!order" class="ppage__meta" role="status">讀取中…</p>

    <div v-if="order" class="chn-order">
      <div class="chn-order__main">
        <section class="ppage__section">
          <dl class="chn-dl">
            <dt>狀態</dt>
            <dd data-testid="order-status">{{ order.status_label }}<span v-if="order.status_raw" class="ppage__meta">（平台：{{ order.status_raw }}）</span></dd>
            <template v-if="order.placed_at">
              <dt>下單時間</dt>
              <dd>{{ taipeiTime(order.placed_at) }}</dd>
            </template>
            <template v-if="order.order_total !== null">
              <dt>訂單金額</dt>
              <dd class="num">{{ yuan(order.order_total) }} 元</dd>
            </template>
          </dl>
        </section>

        <section v-if="order.attention_text && order.attention" class="ppage__section chn-order__attention" data-testid="order-attention">
          <h2 class="ppage__section-title">需要處理</h2>
          <AttentionText :text="order.attention_text" />
          <AttentionActions :order-id="order.id" :attention="order.attention" :actions="order.attention_actions ?? []" :row-version="order.row_version" :name="firstName" @done="done" @stale="stale" />
        </section>
        <p v-if="coveredHint" class="erp-void" role="note" data-testid="order-covered-hint">
          另外還有一項：買方的發票資訊不正確（錯誤代碼 {{ coveredHint }}），銷售訂單沒有帶入統編與載具。處理完上面這一項之後會再提醒。
        </p>
        <p v-if="notice" class="ppage__ok" role="status" data-testid="order-notice">{{ notice }}</p>

        <section class="ppage__section">
          <h2 class="ppage__section-title">買方與收件人</h2>
          <dl class="chn-dl">
            <dt>買方</dt>
            <dd>{{ [order.unified.buyer?.name, order.unified.buyer?.phone].filter(Boolean).join("・") || "—" }}</dd>
            <dt>收件人</dt>
            <dd>{{ [order.unified.recipient?.name, order.unified.recipient?.phone].filter(Boolean).join("・") || "—" }}</dd>
            <dt>送到</dt>
            <dd>{{ order.unified.recipient?.cvs ? `超商門市 ${order.unified.recipient.cvs.store_name || order.unified.recipient.cvs.store_id || ""}`.trim() : order.unified.recipient?.address || "—" }}</dd>
          </dl>
        </section>

        <section v-if="order.unified.lines?.length" class="ppage__section">
          <h2 class="ppage__section-title">品項</h2>
          <ul class="ppage__list">
            <li v-for="l in order.unified.lines" :key="l.external_line_id" class="ppage__row">
              <span class="ppage__main"><span class="ppage__name">{{ l.name }}</span><span class="ppage__meta">貨號 {{ l.seller_sku || "（沒有填）" }}</span></span>
              <span class="num">{{ l.quantity }} × {{ centsText(l.unit_price_cents) }} 元</span>
            </li>
          </ul>
        </section>

        <section class="ppage__section" data-testid="order-timeline">
          <h2 class="ppage__section-title">時間軸</h2>
          <p v-if="!order.timeline.length" class="ppage__empty">還沒有紀錄。</p>
          <ol class="chn-timeline">
            <li v-for="(e, i) in order.timeline" :key="i" class="chn-timeline__item" :data-testid="`timeline-${e.kind}`">
              <time class="chn-timeline__at">{{ when(e) }}</time>
              <span>{{ e.text }}</span>
            </li>
          </ol>
        </section>
      </div>

      <aside class="ppage__section chn-order__side" data-testid="order-sales">
        <h2 class="ppage__section-title">銷售訂單</h2>
        <template v-if="order.sales_order">
          <RouterLink v-if="salesLink" :to="salesLink" class="btn btn--sm" data-testid="order-sales-link">{{ order.sales_order.doc_no ?? "打開銷售訂單" }}</RouterLink>
          <span v-else>{{ order.sales_order.doc_no ?? "" }}</span>
        </template>
        <p v-else class="ppage__meta">還沒有建立銷售訂單。</p>
      </aside>
    </div>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-order {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(200px, 260px);
  gap: calc(var(--gap) * 1.25);
  align-items: start;
}
.chn-order__main {
  display: grid;
  gap: calc(var(--gap) * 1.25);
  min-width: 0;
}
.chn-order__side {
  position: sticky;
  top: 12px;
}
.chn-dl {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 4px 16px;
  margin: 0;
}
.chn-dl dt {
  color: var(--ink-dim);
}
.chn-dl dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.chn-timeline {
  list-style: none;
  margin: 0;
  padding: 0 0 0 12px;
  border-left: 2px solid var(--line);
  display: grid;
  gap: 8px;
}
.chn-timeline__item {
  display: grid;
  gap: 2px;
  overflow-wrap: anywhere;
}
.chn-timeline__at {
  font-size: 0.8rem;
  color: var(--ink-dim);
  font-variant-numeric: tabular-nums;
}
@media (max-width: 760px) {
  .chn-order {
    grid-template-columns: 1fr;
  }
  .chn-order__side {
    position: static;
    order: -1;
  }
  .chn-dl {
    grid-template-columns: 1fr;
    gap: 0;
  }
  .chn-dl dd {
    margin-bottom: 6px;
  }
}
</style>
