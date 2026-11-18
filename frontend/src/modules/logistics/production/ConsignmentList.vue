<script setup lang="ts">
import { onMounted, ref, watch } from "vue";
import { ApiError } from "../../../api/client";
import type { LogConsignment } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchConsignments, LOG_API } from "./logisticsApi";

/**
 * 最近的託運單（`GET /api/v1/logistics/consignments?group=`，新到舊，可以載入更多）：平台訂單編號、
 * 後端的一句話（`label`，例如「已在全家中和店等待取貨」）與官方貨態查詢頁連結。後端說可以作廢
 * （`can_void`）的才有「作廢」按鈕（`logistics:write`），旁邊顯示後端的 `void_hint`，作廢成功後再顯示一次。
 */
const props = defineProps<{ group: string; refreshToken?: number; showTracking?: boolean }>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();
const { can } = usePermissions();

const items = ref<LogConsignment[]>([]);
const nextCursor = ref<string | null>(null);
const loaded = ref(false);
const error = ref("");
const notice = ref("");
const moreBusy = ref(false);
let generation = 0;

async function load(): Promise<void> {
  const mine = ++generation;
  error.value = "";
  try {
    const page = await fetchConsignments(props.group);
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
    const page = await fetchConsignments(props.group, nextCursor.value);
    if (mine !== generation) return;
    items.value = [...items.value, ...page.items];
    nextCursor.value = page.next_cursor;
  } catch (err) {
    if (mine === generation) error.value = erpErrorMessage(err);
  } finally {
    moreBusy.value = false;
  }
}

async function voidOne(c: LogConsignment): Promise<void> {
  if (store.busy) return;
  error.value = "";
  notice.value = "";
  const hint = c.void_hint;
  const res = await store.run("POST", LOG_API.void(c.id), {}, { recordVersion: c.row_version, localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (err instanceof ApiError && (err.status === 409 || err.status === 412)) await load();
    return;
  }
  notice.value = hint ? `託運單已作廢。${hint}` : "託運單已作廢。";
  await load();
  emit("changed");
}

watch(
  () => [props.group, props.refreshToken],
  () => void load(),
);
onMounted(() => void load());
</script>

<template>
  <div class="logc" :data-testid="`consignments-${group}`">
    <p v-if="notice" class="ppage__ok" role="status" data-testid="consignment-notice">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="consignment-error">{{ error }}</p>
    <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty">還沒有託運單。</p>
    <ul class="ppage__list">
      <li v-for="c in items" :key="c.id" class="ppage__row logc__row" :data-testid="`consignment-${c.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ c.external_order_id ?? c.sales_order?.doc_no ?? "" }}</span>
          <span class="logc__label" data-testid="consignment-label">{{ c.label }}</span>
          <span v-if="showTracking && c.tracking_number" class="ppage__meta">單號 <code>{{ c.tracking_number }}</code></span>
          <a v-if="c.tracking_url" :href="c.tracking_url" target="_blank" rel="noopener noreferrer" class="ppage__meta">到{{ c.carrier_label }}查貨態</a>
        </div>
        <div v-if="c.can_void && can('logistics:write')" class="logc__void">
          <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`consignment-void-${c.id}`" @click="voidOne(c)">作廢</button>
          <span v-if="c.void_hint" class="ppage__meta" data-testid="consignment-void-hint">{{ c.void_hint }}</span>
        </div>
      </li>
    </ul>
    <button v-if="nextCursor" type="button" class="btn btn--sm ppage__more" :disabled="moreBusy" data-testid="consignments-more" @click="more">載入更多</button>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.logc {
  display: grid;
  gap: 8px;
}
.logc__row {
  flex-wrap: wrap;
  gap: 8px;
}
.logc__label {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.logc__void {
  display: grid;
  gap: 4px;
  max-width: 320px;
}
</style>
