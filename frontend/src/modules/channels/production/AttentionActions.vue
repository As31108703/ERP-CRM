<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ApiError } from "../../../api/client";
import type { ItemOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import { CHN_API, fetchOrder, searchItems } from "./channelsApi";

/**
 * 一張平台訂單的待處理動作（`channels:write`）：只顯示後端 `attention_actions` 給的按鈕（名稱也是後端的）——
 * `rematch`（`channel_order.rematch`）與 `resolve`（`channel_order.resolve {note, attention}`，說明必填，
 * 並帶畫面上的待處理代碼，後端發現已經不是這一項時回 409）。兩個都帶訂單的 `row_version`（`If-Match-Record`）；
 * 沒有版本號時（舊資料），按下去才讀一次詳情取得；詳情的待處理代碼或更新時間和畫面上的不同（訂單在這之間變了），
 * 就不送出，通知父元件重新讀取（避免把使用者沒看過的另一項待處理標記成已處理）。送出後遇到 409／412
 * （版本不符）也通知父元件重新讀取。前端不依代碼分類。
 * 後端的 `attention_helpers` 有 `item_search`（貨號問題）時另有「用品名搜尋本系統商品」的輔助框：只呼叫商品查詢（GET），只提供
 * 「複製商品編號」，不送出任何對應。
 */
const props = defineProps<{ orderId: string; attention: string; actions: { code: string; label: string }[]; helpers?: string[]; rowVersion?: number; updatedAt?: string; name?: string }>();
const emit = defineEmits<{ done: [message: string]; stale: [message: string] }>();
const CHANGED = "這筆訂單剛有更新，已重新讀取，請再看一次。";
const store = useWorkspaceStore();
const { can } = usePermissions();

const error = ref("");
const resolving = ref(false);
const note = ref("");

async function version(): Promise<number | null> {
  if (props.rowVersion !== undefined) return props.rowVersion;
  try {
    const fresh = await fetchOrder(props.orderId);
    if (fresh.attention !== props.attention || (props.updatedAt !== undefined && fresh.updated_at !== props.updatedAt)) {
      emit("stale", CHANGED);
      return null;
    }
    return fresh.row_version;
  } catch (err) {
    error.value = erpErrorMessage(err);
    return null;
  }
}

async function send(path: string, body: Record<string, unknown>, done: string): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const v = await version();
  if (v === null) return;
  const res = await store.run("POST", path, body, { recordVersion: v, localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (err instanceof ApiError && (err.status === 409 || err.status === 412)) emit("stale", "");
    return;
  }
  resolving.value = false;
  note.value = "";
  emit("done", done);
}

// 重新讀取後待處理換了一項：收起「我已處理」的說明框（說明是寫給上一項的）
watch(
  () => props.attention,
  () => {
    resolving.value = false;
    note.value = "";
  },
);

const rematchAction = computed(() => props.actions.find((a) => a.code === "rematch") ?? null);
const resolveAction = computed(() => props.actions.find((a) => a.code === "resolve") ?? null);
const rematch = () => send(CHN_API.rematch(props.orderId), {}, "已重新比對。");
function resolve(): void {
  if (!note.value.trim()) {
    error.value = "請寫下怎麼處理的。";
    return;
  }
  void send(CHN_API.resolve(props.orderId), { note: note.value.trim(), attention: props.attention }, "已標記為處理完成。");
}

// ---- 貨號輔助框 ----
const skuProblem = computed(() => (props.helpers ?? []).includes("item_search") && can("inventory:read"));
const query = ref(props.name ?? "");
const results = ref<ItemOut[] | null>(null);
const searchError = ref("");
const copied = ref("");

async function search(): Promise<void> {
  const text = query.value.trim();
  searchError.value = "";
  copied.value = "";
  if (!text) return;
  try {
    results.value = await searchItems(text);
  } catch (err) {
    results.value = null;
    searchError.value = erpErrorMessage(err);
  }
}

async function copy(code: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(code);
    copied.value = `已複製商品編號 ${code}，請貼到平台後台的貨號欄。`;
  } catch {
    copied.value = `無法自動複製，請手動複製商品編號 ${code}。`;
  }
}
</script>

<template>
  <div class="chn-act">
    <div v-if="skuProblem" class="chn-sku" data-testid="sku-helper">
      <form class="chn-sku__form" novalidate @submit.prevent="search">
        <label class="field">
          <span class="field__label">用品名搜尋本系統商品</span>
          <input v-model="query" type="search" maxlength="100" data-testid="sku-query" />
        </label>
        <button type="submit" class="btn btn--sm" data-testid="sku-search">搜尋</button>
      </form>
      <p class="ppage__meta">找到後把商品編號填進平台後台的貨號欄，再按「重新比對」。這裡不會改任何資料。</p>
      <p v-if="searchError" class="ppage__error" role="alert">{{ searchError }}</p>
      <p v-else-if="results && !results.length" class="ppage__empty">找不到符合的商品。</p>
      <ul v-else-if="results" class="ppage__list">
        <li v-for="i in results" :key="i.id" class="ppage__row" :data-testid="`sku-result-${i.code}`">
          <span class="ppage__main"><span class="ppage__name">{{ i.name }}</span><code>{{ i.code }}</code></span>
          <button type="button" class="btn btn--sm" :data-testid="`sku-copy-${i.code}`" @click="copy(i.code)">複製商品編號</button>
        </li>
      </ul>
      <p v-if="copied" class="ppage__ok" role="status" data-testid="sku-copied">{{ copied }}</p>
    </div>

    <div v-if="can('channels:write') && (rematchAction || resolveAction)" class="ppage__actions">
      <button v-if="rematchAction" type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="attention-rematch" @click="rematch">{{ rematchAction.label }}</button>
      <button v-if="resolveAction && !resolving" type="button" class="btn btn--sm" :disabled="store.busy" data-testid="attention-resolve" @click="resolving = true">{{ resolveAction.label }}</button>
    </div>
    <form v-if="resolving && resolveAction" class="chn-act__resolve" novalidate data-testid="attention-resolve-form" @submit.prevent="resolve">
      <label class="field">
        <span class="field__label">怎麼處理的（必填）</span>
        <textarea v-model="note" rows="2" maxlength="500" data-testid="attention-note" />
      </label>
      <div class="ppage__actions">
        <button type="submit" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="attention-resolve-submit">送出</button>
        <button type="button" class="btn btn--sm" @click="resolving = false">取消</button>
      </div>
    </form>
    <p v-if="error" class="ppage__error" role="alert" data-testid="attention-error">{{ error }}</p>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-act {
  display: grid;
  gap: 8px;
}
.chn-sku {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border: 1px dashed var(--line);
}
.chn-sku__form {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: flex-end;
}
.chn-sku__form .field {
  flex: 1 1 220px;
}
.chn-act__resolve {
  display: grid;
  gap: 6px;
  max-width: 560px;
}
</style>
