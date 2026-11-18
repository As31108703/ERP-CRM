<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvAttentionItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, fetchAttention, invoicePath } from "./api";
import { countdownText } from "./countdown";
import "./einvoice.css";

/**
 * 需要處理：每筆一句原因（後端的 `title`）、下一步（`next_step`），有期限的加上倒數。
 * 原因與下一步都是後端的白話，照登；點號碼到發票明細處理。新的代碼（例如每日比對失敗）照樣只顯示這兩句。
 * 通路彙總發票作廢或草稿撤回時，後端的 `actions.rebuild_draft` 為 true 就顯示「重建彙總發票草稿」
 * （`POST /platform-requests/{request_id}/rebuild-draft {}`，不帶 `If-Match-Record`），結果照登。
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
          <p v-if="failures[key(item, i)]" class="ppage__error" role="alert" data-testid="einv-attention-error-item">{{ failures[key(item, i)] }}</p>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
