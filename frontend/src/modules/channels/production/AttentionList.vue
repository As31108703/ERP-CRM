<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ChnOrder } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import AttentionActions from "./AttentionActions.vue";
import AttentionText from "./AttentionText.vue";
import { fetchOrders, orderPath } from "./channelsApi";

/**
 * 待處理（`GET /api/v1/channels/orders?attention=any`）：每筆是後端的「問題 → 原因 → 怎麼修」，
 * 加上「重新比對」「我已處理」與貨號輔助框（見 `AttentionActions`）。處理完重新讀取並通知父元件
 * （通路卡片上的「需要處理 N 筆」跟著更新）。
 */
const props = defineProps<{ accountId?: string | null }>();
const emit = defineEmits<{ changed: []; showAll: [] }>();

const items = ref<ChnOrder[]>([]);
const nextCursor = ref<string | null>(null);
const loaded = ref(false);
const error = ref("");
const notice = ref("");
const moreBusy = ref(false);
/** 重新讀取時加一：讀到一半的「載入更多」結果作廢，不接到新的清單後面。 */
let generation = 0;

async function load(): Promise<void> {
  const mine = ++generation;
  error.value = "";
  try {
    const page = await fetchOrders({ attention: "any", channel_account_id: props.accountId ?? undefined });
    if (mine !== generation) return;
    items.value = page.items;
    nextCursor.value = page.next_cursor;
  } catch (err) {
    if (mine === generation) error.value = erpErrorMessage(err);
  } finally {
    if (mine === generation) loaded.value = true;
  }
}

async function more(): Promise<void> {
  if (!nextCursor.value || moreBusy.value) return;
  const mine = generation;
  moreBusy.value = true;
  try {
    const page = await fetchOrders({ attention: "any", channel_account_id: props.accountId ?? undefined, cursor: nextCursor.value });
    if (mine !== generation) return;
    items.value = [...items.value, ...page.items];
    nextCursor.value = page.next_cursor;
  } catch (err) {
    if (mine === generation) error.value = erpErrorMessage(err);
  } finally {
    moreBusy.value = false;
  }
}

async function done(message: string): Promise<void> {
  notice.value = message;
  await load();
  emit("changed");
}

/** 訂單在畫面讀取之後變了：重新讀取清單（`message` 空白時錯誤由那一筆自己說明）。 */
async function stale(message: string): Promise<void> {
  notice.value = message;
  await load();
}

watch(
  () => props.accountId,
  () => void load(),
);
onMounted(() => void load());
defineExpose({ reload: load });
</script>

<template>
  <div class="chn-attention" data-testid="attention-list">
    <p v-if="accountId" class="ppage__meta" data-testid="attention-filtered">
      只看這個賣場的待處理。<button type="button" class="btn btn--sm btn--ghost" data-testid="attention-show-all" @click="emit('showAll')">看全部</button>
    </p>
    <p v-if="notice" class="ppage__ok" role="status" data-testid="attention-notice">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty" data-testid="attention-empty">目前沒有需要處理的平台訂單。</p>
    <ul class="ppage__list">
      <li v-for="o in items" :key="o.id" class="ppage__row chn-attention__row" :data-testid="`attention-${o.id}`">
        <div class="ppage__main">
          <span class="ppage__name">
            <RouterLink :to="orderPath(o.id)">{{ o.external_order_id }}</RouterLink>
            <span class="ppage__meta">{{ o.account_label ?? "" }}・{{ o.status_label }}</span>
          </span>
          <AttentionText v-if="o.attention_text" :text="o.attention_text" />
        </div>
        <AttentionActions v-if="o.attention" class="chn-attention__actions" :order-id="o.id" :attention="o.attention" :actions="o.attention_actions ?? []" :helpers="o.attention_helpers ?? []" :row-version="o.row_version" :updated-at="o.updated_at" @done="done" @stale="stale" />
      </li>
    </ul>
    <button v-if="nextCursor" type="button" class="btn btn--sm ppage__more" :disabled="moreBusy" data-testid="attention-more" @click="more">載入更多</button>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-attention__row {
  flex-direction: column;
  align-items: stretch;
  gap: 8px;
}
.chn-attention__actions {
  width: 100%;
}
</style>
