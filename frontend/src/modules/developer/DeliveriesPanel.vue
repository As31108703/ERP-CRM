<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import type { DevDelivery, DevOptions } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import { taipeiTime } from "../einvoice/production/api";
import { erpErrorMessage } from "../shared/production/errors";
import { DEV_API, fetchDeliveries, labelOf } from "./developerApi";

/**
 * 投遞紀錄（`GET /api/v1/developer/deliveries`）：每次投遞的時間、事件、狀態碼、回應前 512 字元
 * （後端已遮蔽）與下次重送時間。送不到（`failed`）的可以「手動重送」（`webhook_delivery.redeliver`）。
 * `refreshToken` 變動時重新讀取（例如送出測試事件之後）。
 */
const props = defineProps<{ options: DevOptions; refreshToken: number }>();
const store = useWorkspaceStore();

const EXCERPT_MAX = 512;
const items = ref<DevDelivery[]>([]);
const nextCursor = ref<string | null>(null);
const loaded = ref(false);
const loadError = ref("");
const moreBusy = ref(false);
const rowError = ref<Record<string, string>>({});

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const page = await fetchDeliveries();
    items.value = page.items;
    nextCursor.value = page.next_cursor;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

async function more(): Promise<void> {
  if (!nextCursor.value || moreBusy.value) return;
  moreBusy.value = true;
  try {
    const page = await fetchDeliveries(nextCursor.value);
    items.value = [...items.value, ...page.items];
    nextCursor.value = page.next_cursor;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    moreBusy.value = false;
  }
}

async function redeliver(d: DevDelivery): Promise<void> {
  if (store.busy) return;
  const id = String(d.id);
  rowError.value = { ...rowError.value, [id]: "" };
  const res = await store.run("POST", DEV_API.redeliver(d.id), {}, { localError: true });
  if (res === null) {
    rowError.value = { ...rowError.value, [id]: store.lastError ? erpErrorMessage(store.lastError) : store.error };
    return;
  }
  await load();
}

const eventLabel = (value: string) => labelOf(props.options.webhook_events, value);
const excerpt = (d: DevDelivery) => (d.last_response_excerpt ?? "").slice(0, EXCERPT_MAX);

watch(
  () => props.refreshToken,
  () => void load(),
);
onMounted(() => void load());
</script>

<template>
  <section class="ppage__section" data-testid="dev-deliveries">
    <div class="ppage__section-head">
      <h2 class="ppage__section-title">投遞紀錄</h2>
      <button type="button" class="btn btn--sm" data-testid="deliveries-reload" @click="load">重新整理</button>
    </div>
    <p class="ppage__lead">送不到時系統會自動重送，滿 3 天仍失敗就停止；停止後可以在這裡手動重送。</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty">還沒有任何投遞。</p>
    <ul v-else class="ppage__list">
      <li v-for="d in items" :key="String(d.id)" class="ppage__row dev-delivery" :data-testid="`delivery-${d.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ eventLabel(d.event_type) }}</span>
          <span class="ppage__meta">
            {{ taipeiTime(d.created_at) }}・{{ d.status_label ?? d.status }}・第 {{ d.attempt }} 次・狀態碼
            <span class="num" data-testid="delivery-code">{{ d.last_status_code ?? "—" }}</span>
          </span>
          <span class="ppage__meta dev-mono">{{ d.event_id }}</span>
          <span v-if="d.last_error" class="ppage__meta">錯誤：{{ d.last_error }}</span>
          <span v-if="d.next_attempt_at" class="ppage__meta">下次重送：{{ taipeiTime(d.next_attempt_at) }}</span>
          <pre v-if="excerpt(d)" class="dev-excerpt" data-testid="delivery-excerpt">{{ excerpt(d) }}</pre>
        </div>
        <div v-if="d.status === 'failed'" class="ppage__actions">
          <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`delivery-redeliver-${d.id}`" @click="redeliver(d)">手動重送</button>
        </div>
        <p v-if="rowError[String(d.id)]" class="ppage__error" role="alert">{{ rowError[String(d.id)] }}</p>
      </li>
    </ul>
    <button v-if="nextCursor" type="button" class="btn btn--sm ppage__more" :disabled="moreBusy" data-testid="deliveries-more" @click="more">載入更多</button>
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.dev-mono {
  font-family: var(--font-mono);
}
.dev-excerpt {
  margin: 4px 0 0;
  padding: 6px 8px;
  max-height: 8em;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-family: var(--font-mono);
  font-size: 0.8rem;
  border: 1px solid var(--line);
}
</style>
