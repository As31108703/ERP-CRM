<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { ApiError } from "../../../api/client";
import type { EinvAllowance, EinvDetail } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { downloadProof, EINV_API, fetchInvoice, INVOICES_PATH, invoicePath, taipeiTime, yuan } from "./api";
import { countdownText } from "./countdown";
import InvoiceActionDialog, { type ActionKind } from "./InvoiceActionDialog.vue";
import "./einvoice.css";

/**
 * 一張發票的明細。按鈕只照後端的 `actions`（「作廢」「折讓」「註銷重開」「重試」「修正」「確認開立」
 * 「下載證明聯」與折讓單的動作）；狀態、稅別、載具都用後端的 `*_label`，載具只有遮罩後的號碼。
 * 提醒（`warnings`，例如自動作廢的 B2B 發票要聯絡買方 `b2b_contact_buyer`）與錯誤訊息照登；
 * 作廢紀錄有來源（例如銷貨退回自動作廢）時照登後端的 `source_label`。
 * 品項金額的欄名依發票種類寫明含稅或未稅（有統編的發票明細是未稅）。
 * 作廢或註銷、折讓作廢的送出工作停住時，後端的 `actions.retry_void` 為 true 就顯示「重新送出作廢」
 * （`POST …/retry-void {}`，帶 `If-Match-Record`）。
 * 動作失敗是 409／412（別人或背景工作剛改過這張發票）時重新讀取明細，拿到新的版本號與按鈕，錯誤訊息留著。
 */
const route = useRoute();
const store = useWorkspaceStore();
const id = computed(() => String(route.params.id ?? ""));

const inv = shallowRef<EinvDetail | null>(null);
const loadError = ref("");
const error = ref("");
const notice = ref("");
const dialog = ref<ActionKind | null>(null);
const target = ref<EinvAllowance | null>(null);
const now = ref(new Date());
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = "";
  try {
    const out = await fetchInvoice(id.value);
    if (mine !== seq) return;
    inv.value = out;
    now.value = new Date();
  } catch (err) {
    if (mine === seq) loadError.value = erpErrorMessage(err);
  }
}

function open(kind: ActionKind, allowance: EinvAllowance | null = null): void {
  error.value = "";
  notice.value = "";
  target.value = allowance;
  dialog.value = kind;
}

async function done(message: string): Promise<void> {
  dialog.value = null;
  notice.value = message;
  await load();
}

/** 不需要填資料的動作（重試、依最新撥款資料更新、重新送出作廢）直接送出。 */
async function simple(verb: "retry" | "refresh-draft" | "retry-void", label: string): Promise<void> {
  const d = inv.value;
  if (!d) return;
  await post(EINV_API.invoiceVerb(d.id, verb), d.row_version, label);
}

/** 重新送出折讓單的作廢（折讓單自己的版本號）。 */
async function retryAllowanceVoid(a: EinvAllowance): Promise<void> {
  await post(EINV_API.allowanceRetryVoid(a.id), a.row_version, `重新送出折讓單 ${a.allowance_number} 的作廢`);
}

async function post(path: string, version: number, label: string): Promise<void> {
  if (store.busy) return;
  error.value = "";
  notice.value = "";
  const res = await store.run("POST", path, {}, { recordVersion: version, localError: true });
  if (res === null) {
    const err = store.lastError;
    error.value = err ? erpErrorMessage(err) : store.error;
    if (isStale(err)) await load();
    return;
  }
  notice.value = `已送出：${label}。`;
  await load();
}

/** 409／412：發票已經被改過，畫面上的版本號與按鈕都過期了。 */
function isStale(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 409 || err.status === 412);
}

/** 對話框送出遇到 409／412：重新讀取明細（對話框與錯誤訊息留著）。 */
function stale(): void {
  void load();
}

/** 下載證明聯；下載中停用按鈕，連點不會下載兩次。 */
const downloading = ref(false);
async function proof(): Promise<void> {
  const d = inv.value;
  if (!d || downloading.value) return;
  error.value = "";
  downloading.value = true;
  try {
    const problem = await downloadProof(d.id, d.number);
    if (problem) error.value = problem;
  } finally {
    downloading.value = false;
  }
}

const when = taipeiTime;

const amountHead = computed(() => (inv.value?.kind === "b2b" ? "金額（元，未稅）" : "金額（元，含稅）"));
const anyAction = computed(() => {
  const a = inv.value?.actions;
  return Boolean(a && (a.void.allowed || a.cancel_reissue.allowed || a.allowance.allowed || a.retry || a.retry_void || a.fix || a.issue_draft || a.refresh_draft || a.proof_pdf));
});

watch(id, () => {
  inv.value = null;
  void load();
});
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-einv-invoice">
    <PageHead code="EIV" :title="inv ? `發票 ${inv.number ?? '（尚未配號）'}` : '發票'" lead="發票的內容、折讓與作廢紀錄。發票開出後不能修改，更正要作廢、註銷重開或開折讓單。">
      <RouterLink :to="INVOICES_PATH" class="btn">回發票清單</RouterLink>
    </PageHead>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="einv-load-error">{{ loadError }}</p>
    <p v-else-if="!inv" class="ppage__meta" role="status">讀取中…</p>

    <template v-if="inv">
      <section class="ppage__section">
        <div class="einv-head">
          <span class="einv-badge" :data-status="inv.status" data-testid="einv-status">{{ inv.status_label }}</span>
          <template v-if="inv.simulated">
            <span class="einv-tag" data-testid="einv-simulated">模擬</span>
            <span class="ppage__meta">不是真的發票</span>
          </template>
        </div>
        <ul v-if="inv.warnings.length" class="ppage__list" data-testid="einv-warnings">
          <li v-for="w in inv.warnings" :key="w.code" class="erp-void" role="status">{{ w.label }}</li>
        </ul>
        <p v-if="inv.last_error?.message" class="erp-void" role="status" data-testid="einv-last-error">{{ inv.last_error.message }}</p>
        <dl class="einv-dl">
          <dt>開立時間</dt>
          <dd>{{ when(inv.issued_at) || "尚未開立" }}</dd>
          <dt>買方</dt>
          <dd>{{ inv.buyer_label }}<template v-if="inv.buyer_tax_id">（統編 {{ inv.buyer_tax_id }}）</template></dd>
          <template v-if="inv.carrier">
            <dt>載具</dt>
            <dd data-testid="einv-carrier">{{ [inv.carrier.type_label, inv.carrier.masked].filter(Boolean).join(" ") }}</dd>
          </template>
          <template v-if="inv.donate_npoban">
            <dt>捐贈碼</dt>
            <dd>{{ inv.donate_npoban }}</dd>
          </template>
          <template v-if="inv.random_number">
            <dt>隨機碼</dt>
            <dd class="num">{{ inv.random_number }}</dd>
          </template>
          <dt>稅別</dt>
          <dd>{{ inv.tax_type_label }}</dd>
          <dt>未稅金額</dt>
          <dd><span class="num">{{ yuan(inv.amounts.net) }}</span> 元</dd>
          <dt>稅額</dt>
          <dd><span class="num">{{ yuan(inv.amounts.tax) }}</span> 元</dd>
          <dt>總計</dt>
          <dd><span class="num">{{ yuan(inv.total_amount) }}</span> 元</dd>
          <template v-if="inv.allowance_total">
            <dt>折讓</dt>
            <dd data-testid="einv-allowed">已折讓 {{ yuan(inv.allowance_total) }} 元</dd>
          </template>
          <template v-if="inv.deadline_at">
            <dt>存證期限</dt>
            <dd data-testid="einv-deadline">{{ when(inv.deadline_at) }}（{{ countdownText(inv.deadline_at, now) }}）</dd>
          </template>
          <template v-if="inv.source?.doc_no">
            <dt>來源單據</dt>
            <dd>{{ inv.source.doc_no }}</dd>
          </template>
          <template v-if="inv.remark">
            <dt>備註</dt>
            <dd>{{ inv.remark }}</dd>
          </template>
          <template v-if="inv.reissued_from">
            <dt>重開自</dt>
            <dd><RouterLink :to="invoicePath(inv.reissued_from.id)" data-testid="einv-reissued-from">{{ inv.reissued_from.number ?? "原發票" }}</RouterLink></dd>
          </template>
          <template v-if="inv.reissued_to">
            <dt>重開為</dt>
            <dd><RouterLink :to="invoicePath(inv.reissued_to.id)" data-testid="einv-reissued-to">{{ inv.reissued_to.number ?? "新發票（尚未配號）" }}</RouterLink></dd>
          </template>
        </dl>
      </section>

      <section v-if="anyAction || notice || error" class="ppage__section">
        <p v-if="notice" class="ppage__ok" role="status" data-testid="einv-notice">{{ notice }}</p>
        <p v-if="error" class="ppage__error" role="alert" data-testid="einv-error">{{ error }}</p>
        <div class="ppage__actions">
          <button v-if="inv.actions.issue_draft" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="einv-action-issue-draft" @click="open('issue_draft')">確認開立</button>
          <button v-if="inv.actions.refresh_draft" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="einv-action-refresh-draft" @click="simple('refresh-draft', '依最新撥款資料更新')">依最新撥款資料更新</button>
          <button v-if="inv.actions.retry" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="einv-action-retry" @click="simple('retry', '重試')">重試</button>
          <button v-if="inv.actions.retry_void" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="einv-action-retry-void" @click="simple('retry-void', '重新送出作廢')">重新送出作廢</button>
          <button v-if="inv.actions.fix" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="einv-action-fix" @click="open('fix')">修正</button>
          <button v-if="inv.actions.void.allowed" type="button" class="btn" :disabled="store.busy" data-testid="einv-action-void" @click="open('void')">作廢</button>
          <button v-if="inv.actions.allowance.allowed" type="button" class="btn" :disabled="store.busy" data-testid="einv-action-allowance" @click="open('allowance')">折讓</button>
          <button v-if="inv.actions.cancel_reissue.allowed" type="button" class="btn" :disabled="store.busy" data-testid="einv-action-cancel" @click="open('cancel')">註銷重開</button>
          <button v-if="inv.actions.proof_pdf" type="button" class="btn" :disabled="downloading" data-testid="einv-action-proof" @click="proof">{{ downloading ? "下載中…" : "下載證明聯" }}</button>
        </div>
      </section>

      <section class="ppage__section">
        <h2 class="ppage__section-title">品項</h2>
        <div class="erp-scroll">
          <table class="einv-table einv-table--lines" data-testid="einv-lines">
            <thead>
              <tr><th>品名</th><th class="num">數量</th><th class="num" data-testid="einv-lines-amount-head">{{ amountHead }}</th><th>稅別</th></tr>
            </thead>
            <tbody>
              <tr v-for="l in inv.lines" :key="l.seq">
                <td data-label="品名">{{ l.description }}</td>
                <td data-label="數量" class="num">{{ fmtQty(l.qty) }}</td>
                <td :data-label="amountHead" class="num">{{ yuan(l.amount) }}</td>
                <td data-label="稅別">{{ l.tax_type_label }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="inv.allowances.length" class="ppage__section">
        <h2 class="ppage__section-title">折讓單</h2>
        <ul class="ppage__list" data-testid="einv-allowances">
          <li v-for="a in inv.allowances" :key="a.id" class="ppage__row" :data-testid="`einv-allowance-${a.id}`">
            <div class="ppage__main">
              <span class="ppage__name">{{ a.allowance_number }} · <span class="num">{{ yuan(a.total) }}</span> 元 · {{ a.status_label }}</span>
              <span class="ppage__meta">{{ when(a.issued_at) || "尚未開立" }}<template v-if="a.reason"> · {{ a.reason }}</template></span>
              <span v-if="a.last_error?.message" class="ppage__meta">{{ a.last_error.message }}</span>
            </div>
            <div class="ppage__actions">
              <button v-if="a.actions.resolve_issue" type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`einv-allowance-resolve-${a.id}`" @click="open('resolve_issue', a)">確認是否已開立</button>
              <button v-if="a.actions.resolve_void" type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`einv-allowance-resolve-void-${a.id}`" @click="open('resolve_void', a)">確認是否已作廢</button>
              <button v-if="a.actions.retry_void" type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`einv-allowance-retry-void-${a.id}`" @click="retryAllowanceVoid(a)">重新送出作廢</button>
              <button v-if="a.actions.void" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`einv-allowance-void-${a.id}`" @click="open('allowance_void', a)">作廢折讓單</button>
            </div>
          </li>
        </ul>
      </section>

      <section v-if="inv.voids.length" class="ppage__section">
        <h2 class="ppage__section-title">作廢與註銷紀錄</h2>
        <ul class="ppage__list" data-testid="einv-voids">
          <li v-for="v in inv.voids" :key="v.id" class="ppage__row">
            <div class="ppage__main">
              <span class="ppage__name">{{ v.kind_label }} · {{ v.status_label }}<template v-if="v.source_label"> · <span data-testid="einv-void-source">{{ v.source_label }}</span></template></span>
              <span class="ppage__meta">{{ v.reason }}<template v-if="v.done_at"> · {{ when(v.done_at) }}</template></span>
              <span v-if="v.last_error?.message" class="ppage__meta">{{ v.last_error.message }}</span>
            </div>
          </li>
        </ul>
      </section>

      <InvoiceActionDialog :open="dialog !== null" :kind="dialog" :invoice="inv" :allowance="target" @close="dialog = null" @done="done" @stale="stale" />
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
