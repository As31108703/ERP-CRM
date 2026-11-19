<script setup lang="ts">
import { computed, markRaw, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../api/client";
import type { SettlementSummary, SettlementUploadResult } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import { usePermissions } from "../company/production";
import { yuan } from "../accounting/production/components/voucherApi";
import { MAX_FILE_BYTES, readBase64, shortTime } from "../channels/production/channelsApi";
import { erpErrorMessage } from "../shared/production/errors";
import { problemText } from "../shared/production/importProblems";
import { CHANNELS_PATH, fetchProblemRows, fetchSettlementSummary, SETTLEMENT_API, type SettlementBatchRow } from "./settlementApi";

/**
 * 撥款報表上傳（撥款對帳頁頂端，`recon:write` 且公司啟用 `settlement_inbox`）：拖放或選檔 →
 * `POST /api/v1/settlement-inbox/imports`（不必先選平台）→ 預檢：後端的 `headline`、每份撥款一列
 * （撥款日、期間、筆數、淨額、狀態用後端的 `status_label`；`status` 是 null 時顯示後端的問題，
 * 沒有問題時「確認後顯示」）、金額不符的列號、可能重複等提示、`other_fee_columns` 與 `notices`、
 * 沒有撥款編號時的 `key_note`、不能匯入的列（框架每列的 `message`，可以略過）→「確認匯入」送框架的
 * confirm → 完成後通知撥款頁重新讀清單。409 `file_is_orders` 照登訊息並連到通路頁。
 */
const emit = defineEmits<{ imported: [] }>();
const store = useWorkspaceStore();
const { canOpen } = usePermissions();

type State = "idle" | "sending" | "account" | "kind" | "orders" | "error" | "preview";
const state = ref<State>("idle");
const fileName = ref("");
let file: File | null = null;
const message = ref("");
const accounts = ref<{ id: string; display_name: string }[]>([]);
const candidates = ref<{ import_kind: string; label: string }[]>([]);
const accountId = ref<string | null>(null);
const importKind = ref<string | null>(null);
const dragging = ref(false);

const batchId = ref<string | null>(null);
const summary = ref<SettlementSummary | null>(null);
const problems = ref<SettlementBatchRow[]>([]);
const previewError = ref("");
const done = ref(false);

const committed = computed(() => summary.value?.status === "committed");
const open = computed(() => Boolean(summary.value) && !committed.value);

function detailList<T>(err: ApiError, key: string): T[] {
  const v = err.detail?.[key];
  return Array.isArray(v) ? (v as T[]) : [];
}

function reset(): void {
  state.value = "idle";
  file = null;
  fileName.value = "";
  message.value = "";
  accounts.value = [];
  candidates.value = [];
  accountId.value = null;
  importKind.value = null;
  batchId.value = null;
  summary.value = null;
  problems.value = [];
  previewError.value = "";
  done.value = false;
}

function pick(next: File | undefined): void {
  if (!next || store.busy || state.value === "sending") return;
  reset();
  fileName.value = next.name;
  if (next.size > MAX_FILE_BYTES) {
    state.value = "error";
    message.value = "檔案太大，單一檔案最多 20 MB。請在平台後台縮小匯出的日期範圍，分成幾個檔案上傳。";
    return;
  }
  file = markRaw(next);
  void send();
}

function onChange(e: Event): void {
  const input = e.target as HTMLInputElement;
  pick(input.files?.[0]);
  input.value = "";
}
function onDrop(e: DragEvent): void {
  dragging.value = false;
  pick(e.dataTransfer?.files?.[0]);
}

/** 讀檔並送出（內容只在這次送出時讀，送完就丟掉；重送時重新讀同一個檔案）。 */
async function send(): Promise<void> {
  if (!file) return;
  state.value = "sending";
  message.value = "";
  let content: string;
  try {
    content = await readBase64(file);
  } catch {
    state.value = "error";
    message.value = "讀不到這個檔案，請重新選擇。";
    file = null;
    return;
  }
  const body: Record<string, unknown> = { file_name: fileName.value, content_base64: content };
  if (accountId.value) body.channel_account_id = accountId.value;
  if (importKind.value) body.import_kind = importKind.value;
  const res = await store.run<SettlementUploadResult>("POST", SETTLEMENT_API.imports, body, { localError: true });
  if (res !== null && res.batch_id) {
    file = null;
    batchId.value = res.batch_id;
    state.value = "preview";
    await load();
    return;
  }
  const err = store.lastError;
  message.value = err ? erpErrorMessage(err) : store.error || "沒有成功，請再試一次。";
  if (err instanceof ApiError && err.code === "channel_account_required") {
    state.value = "account";
    accounts.value = detailList(err, "accounts");
  } else if (err instanceof ApiError && err.code === "file_kind_ambiguous") {
    state.value = "kind";
    candidates.value = detailList(err, "candidates");
  } else if (err instanceof ApiError && err.code === "file_is_orders") {
    state.value = "orders";
    file = null;
  } else {
    state.value = "error";
  }
}

function chooseAccount(id: string): void {
  accountId.value = id;
  void send();
}
function chooseKind(kind: string): void {
  importKind.value = kind;
  void send();
}

async function load(): Promise<void> {
  if (!batchId.value) return;
  try {
    summary.value = await fetchSettlementSummary(batchId.value);
    previewError.value = "";
  } catch (err) {
    previewError.value = erpErrorMessage(err);
    return;
  }
  if (summary.value.unparsable_rows > 0 && !committed.value) {
    try {
      problems.value = await fetchProblemRows(batchId.value);
    } catch {
      problems.value = [];
    }
  } else {
    problems.value = [];
  }
}

async function skip(rowNo: number): Promise<void> {
  if (store.busy || !batchId.value) return;
  previewError.value = "";
  const res = await store.run("POST", SETTLEMENT_API.skip(batchId.value), { rows: [rowNo], skip: true }, { localError: true });
  if (res === null) {
    previewError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  await load();
}

async function confirm(): Promise<void> {
  if (store.busy || !batchId.value || !open.value) return;
  previewError.value = "";
  const res = await store.run("POST", SETTLEMENT_API.confirm(batchId.value), {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    const text = err ? erpErrorMessage(err) : store.error;
    // 預檢之後資料變了或還有沒處理的列：重新讀摘要（訊息留著，不被重讀清掉）
    if (err instanceof ApiError && err.status === 409) await load();
    previewError.value = text;
    return;
  }
  await load();
  done.value = true;
  emit("imported");
}

const period = (from: string, to: string) => (from === to ? from : `${from} ～ ${to}`);
const rowsText = (rows: number[]) => rows.map((n) => `第 ${n} 列`).join("、");
</script>

<template>
  <section class="ppage__section pup" data-testid="payout-upload">
    <label
      class="pup-drop"
      :class="{ 'pup-drop--over': dragging }"
      data-testid="payout-upload-drop"
      @dragover.prevent="dragging = true"
      @dragleave="dragging = false"
      @drop.prevent="onDrop"
    >
      <span class="pup-drop__title">上傳撥款報表</span>
      <span class="pup-drop__lead">把平台後台下載的撥款或對帳報表拖到這裡，或按這裡選檔。不用先選平台，系統會自己認。</span>
      <input type="file" class="pup-drop__input" data-testid="payout-upload-input" :disabled="state === 'sending'" @change="onChange" />
    </label>

    <div v-if="state !== 'idle'" class="pup-file" data-testid="payout-upload-file">
      <div class="pup-file__head">
        <span class="pup-file__name">{{ fileName }}</span>
        <button v-if="state !== 'sending'" type="button" class="btn btn--sm btn--ghost" data-testid="payout-upload-reset" @click="reset">收起</button>
      </div>
      <p v-if="state === 'sending'" class="ppage__meta" role="status">辨識中…</p>

      <template v-else-if="state === 'account'">
        <p class="pup-ask" data-testid="payout-upload-ask-account">{{ message }}</p>
        <p v-if="!accounts.length" class="ppage__meta" data-testid="payout-upload-no-account">
          請先到通路頁新增這個平台的賣場，再重新上傳這份報表。
          <RouterLink v-if="canOpen('erp-channel-connect')" :to="CHANNELS_PATH" data-testid="payout-upload-to-channels">到通路頁</RouterLink>
        </p>
        <div v-else class="ppage__actions">
          <button v-for="a in accounts" :key="a.id" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`payout-upload-account-${a.id}`" @click="chooseAccount(a.id)">{{ a.display_name }}</button>
        </div>
      </template>

      <template v-else-if="state === 'kind'">
        <p class="pup-ask" data-testid="payout-upload-ask-kind">{{ message }}</p>
        <div class="ppage__actions">
          <button v-for="c in candidates" :key="c.import_kind" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`payout-upload-kind-${c.import_kind}`" @click="chooseKind(c.import_kind)">{{ c.label }}</button>
        </div>
      </template>

      <template v-else-if="state === 'orders'">
        <p class="erp-void" role="status" data-testid="payout-upload-orders">{{ message }}</p>
        <RouterLink :to="CHANNELS_PATH" class="btn btn--sm" data-testid="payout-upload-channels-link">到通路頁上傳訂單報表</RouterLink>
      </template>

      <p v-else-if="state === 'error'" class="ppage__error" role="alert" data-testid="payout-upload-error">{{ message }}</p>

      <template v-else-if="state === 'preview'">
        <p v-if="previewError" class="ppage__error" role="alert" data-testid="payout-preview-error">{{ previewError }}</p>
        <p v-if="!summary && !previewError" class="ppage__meta" role="status">讀取預檢結果…</p>
        <template v-if="summary">
          <h3 class="pup-headline" data-testid="payout-preview-headline">{{ summary.headline }}</h3>
          <p class="ppage__meta">賣場：{{ summary.channel_account.display_name }}</p>
          <p v-if="summary.previous_upload" class="erp-void" role="note" data-testid="payout-preview-previous">
            這份檔案在 {{ shortTime(summary.previous_upload.at) }} 由{{ summary.previous_upload.by_name ?? "其他成員" }}匯入過
          </p>

          <template v-if="!summary.details_purged && !committed">
            <ul class="ppage__list" data-testid="payout-preview-statements">
              <li v-for="s in summary.statements" :key="s.statement_key" class="ppage__row pup-stmt" :data-testid="`payout-statement-${s.statement_key}`">
                <span class="ppage__main">
                  <span class="ppage__name">{{ s.kind_label }}<template v-if="s.payout_date">・撥款日 {{ s.payout_date }}</template></span>
                  <span class="ppage__meta">期間 {{ period(s.period_from, s.period_to) }}・{{ s.lines }} 筆・淨額 <span class="num">{{ yuan(s.net_amount) }}</span> 元</span>
                  <span class="pup-status" data-testid="payout-statement-status">{{ s.status_label ?? s.problem?.message ?? "確認後顯示" }}</span>
                  <span v-if="s.mismatched_lines.length" class="pup-warn" data-testid="payout-statement-mismatch">金額不符的列：{{ rowsText(s.mismatched_lines) }}（仍會匯入，對帳時會列為「金額不同」）</span>
                  <span v-for="w in s.warnings" :key="w.code" class="pup-warn" :data-testid="`payout-statement-warning-${w.code}`">{{ w.label }}</span>
                  <span v-if="s.key_note" class="ppage__meta" data-testid="payout-statement-key-note">{{ s.key_note }}</span>
                </span>
              </li>
            </ul>
            <p v-if="!summary.statements.length" class="ppage__empty">這份檔案沒有可以匯入的撥款資料。</p>
          </template>

          <p v-if="summary.other_fee_columns.length && !committed" class="erp-void" role="note" data-testid="payout-preview-other-fees">
            這些欄位不是平台的標準費用欄，已先算進「其他費用」：{{ summary.other_fee_columns.map((c) => `「${c}」`).join("、") }}。
          </p>
          <ul v-if="summary.notices.length && !committed" class="pup-notices" data-testid="payout-preview-notices">
            <li v-for="n in summary.notices" :key="n">{{ n }}</li>
          </ul>

          <div v-if="problems.length && open" class="pup-problems" data-testid="payout-preview-problems">
            <p class="ppage__meta">這些列不能匯入，要修正檔案後重新上傳，或略過這些列才能確認：</p>
            <ul class="ppage__list">
              <li v-for="r in problems" :key="r.row_no" class="ppage__row" :data-testid="`payout-problem-${r.row_no}`">
                <span class="ppage__main">{{ problemText(r.row_no, null, r.message) }}</span>
                <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`payout-skip-${r.row_no}`" @click="skip(r.row_no)">略過這一列</button>
              </li>
            </ul>
          </div>
          <p v-else-if="summary.unparsable_rows && open" class="ppage__meta" data-testid="payout-preview-unparsable">有 {{ summary.unparsable_rows }} 列無法解析：修正檔案後重新上傳，或略過這些列才能確認匯入。</p>

          <p v-if="open" class="ppage__meta" data-testid="payout-preview-basis">略過列或重新上傳後，費用欄的判斷可能跟著改變，確認匯入的內容以這裡最新的摘要為準。</p>

          <div v-if="open" class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy || !summary.statements.length" data-testid="payout-confirm" @click="confirm">確認匯入</button>
          </div>

          <template v-if="committed">
            <p v-if="summary.details_purged" class="ppage__meta" data-testid="payout-preview-purged">{{ summary.details_purged_note ?? "這份檔案的明細已經清除，以下是確認時的結果。" }}</p>
            <p v-else-if="done" class="ppage__ok" role="status" data-testid="payout-preview-done">已匯入，撥款清單已更新。</p>
            <ul class="ppage__list" data-testid="payout-preview-results">
              <li v-for="r in summary.results" :key="r.statement_key" class="ppage__row" :data-testid="`payout-result-${r.statement_key}`">
                <span class="ppage__main">
                  <span class="ppage__name">{{ r.kind_label }} {{ r.statement_key }}</span>
                  <span class="ppage__meta">{{ r.status_label }}<template v-if="r.mismatched_lines.length">・金額不符的列：{{ rowsText(r.mismatched_lines) }}</template></span>
                </span>
              </li>
            </ul>
          </template>
        </template>
      </template>
    </div>
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.pup {
  display: grid;
  gap: 10px;
}
.pup-drop {
  display: grid;
  gap: 6px;
  justify-items: center;
  text-align: center;
  padding: 20px 16px;
  border: 2px dashed var(--line);
  border-radius: var(--radius-sm);
  cursor: pointer;
}
.pup-drop--over {
  border-color: var(--accent);
}
.pup-drop__title {
  font-size: 1.1rem;
  font-weight: 700;
}
.pup-drop__lead {
  color: var(--ink-dim);
  max-width: 560px;
}
.pup-drop__input {
  max-width: 100%;
}
.pup-file {
  display: grid;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
}
.pup-file__head {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}
.pup-file__name {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.pup-ask {
  margin: 0;
  font-weight: 600;
}
.pup-headline {
  margin: 0;
  font-size: 1rem;
  overflow-wrap: anywhere;
}
.pup-stmt .ppage__main {
  display: grid;
  gap: 2px;
}
.pup-status {
  font-weight: 600;
}
.pup-warn {
  color: var(--warn, var(--danger));
  font-size: 0.9rem;
  overflow-wrap: anywhere;
}
.pup-notices {
  margin: 0;
  padding-left: 1.2em;
}
.pup-problems {
  display: grid;
  gap: 6px;
}
</style>
