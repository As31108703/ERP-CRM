<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvAttentionItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, fetchAttention, fetchInvoice, invoicePath } from "./api";
import { countdownText } from "./countdown";
import "./einvoice.css";

/**
 * 需要處理：每筆一句原因（後端的 `title`）、下一步（`next_step`），有期限的加上倒數。
 * 原因與下一步都是後端的白話，照登；點號碼到發票明細處理。新的代碼（例如每日比對失敗）照樣只顯示這兩句。
 * 通路彙總發票作廢或草稿撤回時，後端的 `actions.rebuild_draft` 為 true 就顯示「重建彙總發票草稿」
 * （`POST /platform-requests/{request_id}/rebuild-draft {}`，不帶 `If-Match-Record`），結果照登。
 * 作廢或註銷、折讓作廢的送出工作停住時，照後端的 `actions.retry_void`、`actions.retry_allowance_void` 顯示
 * 「重新送出作廢」（`POST …/invoices/{id}/retry-void`、`…/allowances/{id}/retry-void`，`{}`）。這兩個命令要帶
 * `If-Match-Record`，需要處理清單沒有版本號，所以送出前先讀一次發票明細取得發票或折讓單的 `row_version`。
 * 送出加值中心失敗的發票（第一次失敗就列出），照後端的 `actions.retry_issue` 顯示「重試」
 * （`POST …/invoices/{id}/retry {}`，同樣先讀明細取得 `row_version`；後端以新的世代排入，可能已開出的會先查詢）。
 * 不依代碼另寫說明：按鈕只看 `actions`，原因與下一步照登。失敗（例如 409 已經不卡了）照登後端訊息並重新讀取清單。
 */
const emit = defineEmits<{ loaded: [count: number] }>();

const items = ref<EinvAttentionItem[]>([]);
const loading = ref(true);
const error = ref("");
const now = ref(new Date());
const store = useWorkspaceStore();
/** 動作成功的說明（重新讀取後那一筆可能就不在清單上，所以放在清單上方）。 */
const notice = ref("");
/** 每一筆動作失敗的訊息（鍵是 `key()`）。 */
const failures = ref<Record<string, string>>({});

async function rebuild(item: EinvAttentionItem, k: string): Promise<void> {
  if (store.busy || item.request_id == null) return;
  notice.value = "";
  failures.value = {};
  const res = await store.run("POST", EINV_API.rebuildDraft(item.request_id), {}, { localError: true });
  if (res === null) {
    failures.value = { [k]: store.lastError ? erpErrorMessage(store.lastError) : store.error };
    return;
  }
  notice.value = "已重建彙總發票草稿，請到發票明細確認後開立。";
  await load();
}

/** 重試送出或重新送出作廢：先讀發票明細拿版本號（清單沒有），再送出。 */
async function resend(item: EinvAttentionItem, k: string, which: "issue" | "invoice_void" | "allowance_void"): Promise<void> {
  if (store.busy || !item.invoice_id) return;
  notice.value = "";
  failures.value = {};
  let path: string;
  let version: number;
  try {
    const d = await fetchInvoice(item.invoice_id);
    if (which === "issue") {
      path = EINV_API.invoiceVerb(d.id, "retry");
      version = d.row_version;
    } else if (which === "invoice_void") {
      path = EINV_API.invoiceRetryVoid(d.id);
      version = d.row_version;
    } else {
      const a = d.allowances.find((x) => x.id === item.allowance_id);
      if (!a) {
        failures.value = { [k]: "找不到這張折讓單，請重新整理後再試。" };
        await load();
        return;
      }
      path = EINV_API.allowanceRetryVoid(a.id);
      version = a.row_version;
    }
  } catch (err) {
    failures.value = { [k]: erpErrorMessage(err) };
    return;
  }
  const res = await store.run("POST", path, {}, { recordVersion: version, localError: true });
  if (res === null) {
    failures.value = { [k]: store.lastError ? erpErrorMessage(store.lastError) : store.error };
    await load();
    return;
  }
  notice.value = which === "issue" ? "已重新送出發票。" : "已重新送出作廢。";
  await load();
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const res = await fetchAttention();
    items.value = res.items;
    now.value = new Date();
    emit("loaded", res.count);
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}

function key(item: EinvAttentionItem, i: number): string {
  return `${item.code}:${item.invoice_id ?? ""}:${item.allowance_id ?? ""}:${i}`;
}

onMounted(() => void load());
defineExpose({ reload: load });
</script>

<template>
  <div data-testid="einv-attention">
    <p v-if="notice" class="ppage__ok" role="status" data-testid="einv-attention-notice">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="einv-attention-error">{{ error }}</p>
    <p v-else-if="loading && !items.length" class="ppage__meta" role="status">讀取中…</p>
    <p v-else-if="!items.length" class="ppage__empty" data-testid="einv-attention-empty">目前沒有需要處理的發票。</p>
    <ul class="ppage__list">
      <li v-for="(item, i) in items" :key="key(item, i)" class="ppage__row" :data-testid="`einv-attention-${item.code}`">
        <div class="ppage__main einv-attention">
          <span class="ppage__name">
            <RouterLink v-if="item.invoice_id" :to="invoicePath(item.invoice_id)" data-testid="einv-attention-link">{{ item.number ?? item.source_doc_no ?? "這張發票" }}</RouterLink>
            <template v-else>{{ item.number ?? item.source_doc_no ?? "" }}</template>
            <span v-if="item.source_doc_no && item.number" class="ppage__meta">（{{ item.source_doc_no }}）</span>
          </span>
          <p class="einv-attention__reason" data-testid="einv-attention-title">{{ item.title }}</p>
          <p v-if="item.next_step" class="einv-attention__next" data-testid="einv-attention-next">{{ item.next_step }}</p>
          <p v-if="item.deadline_at" class="einv-attention__due" data-testid="einv-attention-countdown">{{ countdownText(item.deadline_at, now) }}</p>
          <p v-if="item.actions?.rebuild_draft && item.request_id != null" class="ppage__actions">
            <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="einv-attention-rebuild" @click="rebuild(item, key(item, i))">重建彙總發票草稿</button>
          </p>
          <p v-if="item.actions?.retry_issue && item.invoice_id" class="ppage__actions">
            <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="einv-attention-retry-issue" @click="resend(item, key(item, i), 'issue')">重試</button>
          </p>
          <p v-if="item.actions?.retry_void && item.invoice_id" class="ppage__actions">
            <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="einv-attention-retry-void" @click="resend(item, key(item, i), 'invoice_void')">重新送出作廢</button>
          </p>
          <p v-if="item.actions?.retry_allowance_void && item.invoice_id && item.allowance_id" class="ppage__actions">
            <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="einv-attention-retry-allowance-void" @click="resend(item, key(item, i), 'allowance_void')">重新送出折讓單作廢</button>
          </p>
          <p v-if="failures[key(item, i)]" class="ppage__error" role="alert" data-testid="einv-attention-error-item">{{ failures[key(item, i)] }}</p>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
