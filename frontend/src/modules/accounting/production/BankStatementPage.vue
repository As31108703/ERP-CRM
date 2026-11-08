<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { BankLineOut, BankStatementOut, BankSuggestion, ReportColumn } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { docPath } from "../../shared/production/routes";
import BankLineActions from "./BankLineActions.vue";
import { asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { fetchStatement, periodOf, RECON_API } from "./components/reconApi";
import { yuan } from "./components/voucherApi";
import ReconciliationPanel from "./ReconciliationPanel.vue";
import "./money/money.css";

/**
 * 一份銀行對帳單的對帳：
 * 1. 系統對到的建議（`exact`）在上面，可以整批勾選確認；
 * 2. 「可能是」的建議（`possible`）在下面，每筆都要自己按確認；
 * 3. 還沒對上的明細，每筆一組按鈕（後端給的 `actions`）；
 * 4. 全部明細（欄名來自後端 `columns`）與銀行調節表。
 * 建議的文字（`label`、`reason`、`confidence_label`）與明細狀態都照後端原文；畫面不出現記帳術語。
 */
const route = useRoute();
const store = useWorkspaceStore();
const id = computed(() => String(route.params.statementId ?? ""));

const data = shallowRef<BankStatementOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
/** 整批確認勾選的建議 id。 */
const picked = ref<Set<string>>(new Set());
let seq = 0;

interface Pending {
  line: BankLineOut;
  suggestion: BankSuggestion;
}

const lines = computed(() => data.value?.lines ?? []);
const columns = computed<ReportColumn[]>(() => data.value?.columns ?? []);
/** 有建議而且還沒處理的明細（後端只在 `unmatched` 的明細給建議；這裡再以狀態把關）。 */
const open = computed(() => lines.value.filter((l) => l.status === "unmatched"));
const exact = computed<Pending[]>(() => open.value.flatMap((line) => line.suggestions.filter((s) => s.confidence === "exact").map((suggestion) => ({ line, suggestion }))));
const possible = computed<Pending[]>(() => open.value.flatMap((line) => line.suggestions.filter((s) => s.confidence === "possible").map((suggestion) => ({ line, suggestion }))));
/** 還沒對上、後端給了處理按鈕的明細。 */
const todo = computed(() => open.value.filter((l) => (l.actions ?? []).length > 0));

/** 一筆明細只有一個 `exact` 建議時預設勾選；有好幾個時讓使用者自己挑一個。 */
function defaultPicks(out: BankStatementOut): Set<string> {
  const ids = new Set<string>();
  for (const l of out.lines) {
    if (l.status !== "unmatched") continue;
    const ex = l.suggestions.filter((s) => s.confidence === "exact");
    if (ex.length === 1) ids.add(ex[0].id);
  }
  return ids;
}

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const out = await fetchStatement(id.value);
    if (mine !== seq) return;
    data.value = out;
    picked.value = defaultPicks(out);
  } catch (err) {
    if (mine === seq) loadError.value = asApiError(err, "讀不到這份對帳單，請稍後再試。");
  }
}

function setPick(p: Pending, on: boolean): void {
  const next = new Set(picked.value);
  // 同一筆明細只能選一個建議
  for (const s of p.line.suggestions) next.delete(s.id);
  if (on) next.add(p.suggestion.id);
  picked.value = next;
}

const pickedExact = computed(() => exact.value.filter((p) => picked.value.has(p.suggestion.id)).map((p) => p.suggestion.id));

async function confirm(ids: string[]): Promise<void> {
  if (!ids.length || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", RECON_API.confirmMatches(id.value), { suggestion_ids: ids }, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有確認成功，請再試一次。");
    return;
  }
  notice.value = `已確認 ${ids.length} 筆。`;
  await load();
}

function lineDone(message: string): void {
  notice.value = message;
  void load();
}

/** 明細的顯示值：金額欄加千分位，空的顯示空白。 */
function cell(l: BankLineOut, c: ReportColumn): string {
  const v = l.cells?.[c.key];
  if (v === null || v === undefined) return "";
  return c.numeric && typeof v === "number" ? yuan(v) : String(v);
}
/** 卡片上的一行摘要：有值的欄位「欄名 值」，用後端的欄名。 */
function brief(l: BankLineOut): string {
  return columns.value
    .map((c) => ({ c, v: cell(l, c) }))
    .filter((x) => x.v !== "")
    .map((x) => `${x.c.label} ${x.v}`)
    .join(" · ");
}
const matchedLink = (l: BankLineOut) => (l.matched ? docPath(l.matched.kind, l.matched.id) : null);

watch(id, () => void load());
onMounted(() => void load());

const head = computed(() => data.value?.statement ?? null);
const period = computed(() => (head.value ? periodOf(head.value.period_to) : ""));
</script>

<template>
  <div class="ppage" data-testid="page-bank-statement">
    <PageHead code="BK" title="銀行對帳" lead="先確認系統找到的對應，再一筆一筆處理還沒對上的明細。">
      <RouterLink to="/erp/accounting/bank" class="btn">回對帳單清單</RouterLink>
    </PageHead>
    <PlainError :error="loadError" testid="bank-statement-load-error" />

    <template v-if="data && head">
      <section class="ppage__section">
        <dl class="money-dl" data-testid="bank-statement-head">
          <dt>帳戶</dt>
          <dd>{{ head.bank_account_name }}</dd>
          <dt>期間</dt>
          <dd>{{ head.period_from }} ～ {{ head.period_to }}</dd>
          <dt>期初餘額</dt>
          <dd><span class="num">{{ yuan(head.opening_balance) }}</span> 元</dd>
          <dt>期末餘額</dt>
          <dd><span class="num">{{ yuan(head.closing_balance) }}</span> 元</dd>
        </dl>
        <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
        <PlainError :error="error" testid="bank-statement-error" />
      </section>

      <section v-if="exact.length" class="ppage__section" data-testid="recon-exact">
        <h2 class="ppage__section-title">系統找到的對應</h2>
        <p class="ppage__lead">用單號、發票號碼或對方帳號對到的。看一下沒問題，就整批確認。</p>
        <ul class="ppage__list">
          <li v-for="p in exact" :key="p.suggestion.id" class="ppage__row">
            <label class="ppage__check recon-pick">
              <input type="checkbox" :checked="picked.has(p.suggestion.id)" :data-testid="`recon-pick-${p.suggestion.id}`" @change="setPick(p, ($event.target as HTMLInputElement).checked)" />
              <span class="ppage__main">
                <span class="ppage__name">{{ p.suggestion.label }}</span>
                <span class="ppage__meta">{{ brief(p.line) }}</span>
                <span class="ppage__meta">{{ p.suggestion.reason }}</span>
              </span>
            </label>
          </li>
        </ul>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy || !pickedExact.length" data-testid="recon-confirm-all" @click="confirm(pickedExact)">全部確認（{{ pickedExact.length }} 筆）</button>
        </div>
      </section>

      <section v-if="possible.length" class="ppage__section" data-testid="recon-possible">
        <h2 class="ppage__section-title">可能是，要你確認</h2>
        <p class="ppage__lead">只有金額對得上，系統不確定是不是這一筆，請一筆一筆看過再確認。</p>
        <ul class="ppage__list">
          <li v-for="p in possible" :key="p.suggestion.id" class="ppage__row">
            <div class="ppage__main">
              <span class="ppage__name">{{ p.suggestion.label }} <span class="recon-tag">{{ p.suggestion.confidence_label }}</span></span>
              <span class="ppage__meta">{{ brief(p.line) }}</span>
              <span class="ppage__meta">{{ p.suggestion.reason }}</span>
            </div>
            <div class="ppage__actions">
              <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`recon-confirm-${p.suggestion.id}`" @click="confirm([p.suggestion.id])">確認是這筆</button>
            </div>
          </li>
        </ul>
      </section>

      <section class="ppage__section" data-testid="recon-todo">
        <h2 class="ppage__section-title">還沒對上的明細</h2>
        <p v-if="!todo.length" class="ppage__empty">都處理好了。</p>
        <ul class="ppage__list">
          <li v-for="l in todo" :key="l.id" class="ppage__row recon-line" :data-testid="`recon-line-${l.id}`">
            <div class="ppage__main">
              <span class="ppage__name">{{ brief(l) }}</span>
              <span v-if="l.memo" class="ppage__meta">{{ l.memo }}</span>
            </div>
            <BankLineActions :line="l" :bank-account-id="head.bank_account_id" @done="lineDone" />
          </li>
        </ul>
      </section>

      <section class="ppage__section">
        <h2 class="ppage__section-title">全部明細</h2>
        <div class="money-table-wrap">
          <table class="money-table" data-testid="bank-lines">
            <thead>
              <tr>
                <th v-for="c in columns" :key="c.key">{{ c.label }}</th>
                <th>對上的單據</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="l in lines" :key="l.id" :data-testid="`bank-line-${l.id}`">
                <td v-for="c in columns" :key="c.key" :class="{ num: c.numeric }">{{ cell(l, c) }}</td>
                <td>
                  <RouterLink v-if="matchedLink(l)" :to="matchedLink(l)!">{{ l.matched?.doc_no ?? "看單據" }}</RouterLink>
                  <template v-else-if="l.matched">{{ l.matched.doc_no ?? "" }}</template>
                  <template v-if="l.note"> {{ l.note }}</template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <ReconciliationPanel :bank-account-id="head.bank_account_id" :period="period" />
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.recon-pick {
  align-items: flex-start;
  gap: 8px;
}
.recon-tag {
  display: inline-block;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: var(--radius-sm);
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--warn, var(--danger));
  border: 1px solid currentColor;
}
.recon-line {
  flex-wrap: wrap;
}
</style>
