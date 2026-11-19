<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { ApiError } from "../../../api/client";
import type { ChnImportSummary } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage, staleAfter } from "../../shared/production/errors";
import AttentionText from "./AttentionText.vue";
import { CHN_API, fetchSummary, PROGRESS_POLL_DEADLINE_MS, PROGRESS_POLL_MS, shortTime } from "./channelsApi";

/**
 * 一份平台報表的預檢卡（`GET …/imports/{batch_id}/summary`）：標題是後端的 `headline`，三個數字
 * （新訂單、狀態更新、需要處理），一句話 `sentence`，同一份檔案匯入過時提醒是誰、什麼時候。
 * 明細可展開（每筆是後端的三段說明）；後端標為 `error`（這張訂單不能匯入）的列可以「略過這一列」
 * （框架的 skip；略過的那張訂單不會匯入），`warning` 的列會照樣匯入、進待處理，不提供略過。
 * 「確認匯入」送框架的 confirm，之後每 2 秒讀一次 `progress`，顯示「已寫入 {done}／{total}」，
 * 寫完顯示結果並通知父元件。進度最多自動讀 `PROGRESS_POLL_DEADLINE_MS`（背景工作暫停時不會無限讀下去），
 * 之後停止自動更新並說明背景仍會繼續寫入。略過被拒絕（4xx）時重新讀取一次並保留錯誤訊息。
 */
const props = defineProps<{ batchId: string }>();
const emit = defineEmits<{ finished: [] }>();
const store = useWorkspaceStore();

const summary = ref<ChnImportSummary | null>(null);
const error = ref("");
let timer: ReturnType<typeof setTimeout> | null = null;
let alive = true;

const progress = computed(() => summary.value?.progress ?? null);
const writing = computed(() => Boolean(progress.value && progress.value.status !== "done"));
const finished = computed(() => progress.value?.status === "done");
const open = computed(() => Boolean(summary.value && !progress.value && summary.value.status !== "committed"));

/** 讀取失敗時回傳錯誤（成功時 null）。 */
async function load(): Promise<unknown> {
  try {
    summary.value = await fetchSummary(props.batchId);
    error.value = "";
    return null;
  } catch (err) {
    error.value = erpErrorMessage(err);
    return err;
  }
}

/** 連續讀不到進度幾次就停（網路或伺服器錯誤時才重試；4xx 立刻停）。 */
const POLL_FAILURES_MAX = 5;
let failures = 0;
const pollStopped = ref(false);
/** 讀了 `PROGRESS_POLL_DEADLINE_MS` 還沒寫完：停止自動更新（背景仍會繼續寫入）。 */
const timedOut = ref(false);
let deadline = 0;

/**
 * 這次讀進度的錯誤要不要停止輪詢：4xx（批次不見了、沒有權限）立刻停，但 429（請求太頻繁）是暫時的，
 * 與網路或伺服器錯誤一樣連續失敗太多次才停。
 */
function giveUp(err: unknown): boolean {
  if (err === null) {
    failures = 0;
    return false;
  }
  failures++;
  const clientError = err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 429;
  return clientError || failures >= POLL_FAILURES_MAX;
}

function stop(): void {
  if (timer) clearTimeout(timer);
  timer = null;
}

/** 寫入中時每 2 秒讀一次進度；寫完通知父元件（更新卡片與清單）。 */
function schedule(): void {
  stop();
  if (!alive) return;
  if (finished.value) {
    emit("finished");
    return;
  }
  if (!writing.value) return;
  if (!deadline) deadline = Date.now() + PROGRESS_POLL_DEADLINE_MS;
  if (Date.now() >= deadline) {
    timedOut.value = true;
    return;
  }
  timer = setTimeout(async () => {
    timer = null;
    if (giveUp(await load())) {
      pollStopped.value = true;
      return;
    }
    schedule();
  }, PROGRESS_POLL_MS);
}

async function skip(rowNo: number): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const res = await store.run("POST", CHN_API.skip(props.batchId), { rows: [rowNo], skip: true }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    const message = err ? erpErrorMessage(err) : store.error;
    // 被拒絕（例如另一個分頁已經確認或略過）：摘要可能過期，重讀一次，訊息留著
    if (staleAfter(err)) await load();
    error.value = message;
    return;
  }
  await load();
}

async function confirm(): Promise<void> {
  if (store.busy || !open.value) return;
  error.value = "";
  const res = await store.run("POST", CHN_API.confirm(props.batchId), {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    const message = err ? erpErrorMessage(err) : store.error;
    // 預檢之後資料變了或還有沒處理的列：重新讀摘要，讓使用者看到最新的結果（訊息留著，不被重讀清掉）
    if (err instanceof ApiError && err.status === 409) await load();
    error.value = message;
    return;
  }
  await load();
  schedule();
}

onMounted(async () => {
  await load();
  schedule();
});
onBeforeUnmount(() => {
  alive = false;
  stop();
});
</script>

<template>
  <div class="chn-preview" :data-testid="`preview-${batchId}`">
    <p v-if="error" class="ppage__error" role="alert" data-testid="preview-error">{{ error }}</p>
    <p v-if="!summary && !error" class="ppage__meta" role="status">讀取預檢結果…</p>
    <template v-if="summary">
      <h3 class="chn-preview__headline" data-testid="preview-headline">{{ summary.headline }}</h3>
      <p class="ppage__meta">賣場：{{ summary.channel_account.display_name }}</p>
      <div class="chn-preview__stats">
        <div class="chn-stat" data-testid="preview-new"><span class="chn-stat__n">{{ summary.orders.new }}</span><span class="chn-stat__l">新訂單</span></div>
        <div class="chn-stat" data-testid="preview-status-update"><span class="chn-stat__n">{{ summary.orders.status_update }}</span><span class="chn-stat__l">狀態更新</span></div>
        <div class="chn-stat chn-stat--warn" data-testid="preview-attention"><span class="chn-stat__n">{{ summary.orders.attention }}</span><span class="chn-stat__l">需要處理</span></div>
      </div>
      <p class="chn-preview__sentence" data-testid="preview-sentence">{{ summary.sentence }}</p>
      <p v-if="summary.previous_upload" class="erp-void" role="note" data-testid="preview-previous">
        這份檔案在 {{ shortTime(summary.previous_upload.at) }} 由{{ summary.previous_upload.by_name ?? "其他成員" }}匯入過
      </p>
      <p v-if="summary.orders.skipped" class="ppage__meta">已略過 {{ summary.orders.skipped }} 筆，略過的訂單不會匯入。</p>

      <details v-if="summary.attention_items.length" class="chn-preview__details" data-testid="preview-details">
        <summary>看需要處理的明細（{{ summary.attention_items.length }} 筆）</summary>
        <ul class="ppage__list">
          <li v-for="item in summary.attention_items" :key="item.row_no" class="ppage__row chn-preview__item" :data-testid="`preview-item-${item.row_no}`">
            <span class="ppage__meta">第 {{ item.row_no }} 列{{ item.external_order_id ? `・訂單 ${item.external_order_id}` : "" }}</span>
            <AttentionText :text="item.text" />
            <div v-if="open && item.level === 'error'" class="ppage__actions">
              <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`preview-skip-${item.row_no}`" @click="skip(item.row_no)">略過這一列</button>
            </div>
          </li>
        </ul>
      </details>
      <p v-if="summary.unparsable_rows" class="ppage__meta" data-testid="preview-unparsable">有 {{ summary.unparsable_rows }} 列無法解析：修正檔案後重新上傳，或在明細裡略過這些列才能確認匯入。</p>

      <div v-if="open" class="ppage__actions">
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="preview-confirm" @click="confirm">確認匯入</button>
      </div>
      <p v-if="pollStopped" class="ppage__error" role="alert" data-testid="preview-poll-stopped">讀不到寫入進度，已停止自動更新；背景仍會繼續寫入，請稍後重新整理頁面查看結果。</p>
      <p v-if="timedOut && writing" class="erp-void" role="status" data-testid="preview-poll-timeout">還沒寫完，已停止自動更新；背景仍會繼續寫入，請稍後重新整理頁面查看結果。</p>
      <p v-if="writing && progress" class="erp-void" role="status" data-testid="preview-progress">已寫入 {{ progress.done }}／{{ progress.total }}</p>
      <p v-if="finished && progress" class="ppage__ok" role="status" data-testid="preview-result">
        匯入完成：寫入 {{ progress.done }} 筆{{ progress.failed ? `，${progress.failed} 筆沒有成功，可以重新上傳這份檔案再試一次` : "" }}。
      </p>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-preview {
  display: grid;
  gap: 8px;
}
.chn-preview__headline {
  margin: 0;
  font-size: 1rem;
  overflow-wrap: anywhere;
}
.chn-preview__stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.chn-stat {
  display: grid;
  justify-items: center;
  padding: 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.chn-stat__n {
  font-size: 1.4rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.chn-stat__l {
  font-size: 0.8rem;
  color: var(--ink-dim);
}
.chn-stat--warn .chn-stat__n {
  color: var(--warn, var(--danger));
}
.chn-preview__sentence {
  margin: 0;
  font-weight: 600;
}
.chn-preview__details summary {
  cursor: pointer;
}
.chn-preview__item {
  flex-direction: column;
  align-items: stretch;
  gap: 4px;
}
</style>
