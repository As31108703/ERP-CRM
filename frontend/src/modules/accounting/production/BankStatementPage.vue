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
 * 4. 全部明細（欄名來自後端 `columns`）與銀行調節表；已處理的明細有後端給的按鈕時（「取消處理」）放在最後一欄。
 * 整份對帳單的按鈕（`actions`，例如「重新比對」）放在表頭下面。
 * 建議的文字（`label`、`reason`、`confidence_label`）與明細狀態都照後端原文；畫面不出現記帳術語。
 */
const route = useRoute();
const store = useWorkspaceStore();
const id = computed(() => String(route.params.statementId ?? ""));

const data = shallowRef<BankStatementOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
/**
 * 整批確認的選擇，以明細 id 為鍵：`pick` 是選的建議 id（null 是都不選），`seen` 是做選擇時看到的 exact 建議。
 * 重新載入時，明細的 exact 建議都還在 `seen` 裡就沿用使用者的選擇；新明細或出現新建議才套預設。
 */
interface Choice {
  pick: string | null;
  seen: Set<string>;
}
const choices = ref<Map<string, Choice>>(new Map());
let seq = 0;

interface Pending {
  line: BankLineOut;
  suggestion: BankSuggestion;
}

const lines = computed(() => data.value?.lines ?? []);
const columns = computed<ReportColumn[]>(() => data.value?.columns ?? []);
/** 有建議而且還沒處理的明細（後端只在 `unmatched` 的明細給建議；這裡再以狀態把關）。 */
const open = computed(() => lines.value.filter((l) => l.status === "unmatched"));
const exactOf = (l: BankLineOut) => l.suggestions.filter((s) => s.confidence === "exact");
/** 有 exact 建議的明細，每筆底下列出它的建議（多個時是擇一）。 */
const exactLines = computed(() => open.value.filter((l) => exactOf(l).length > 0));
const exact = computed<Pending[]>(() => exactLines.value.flatMap((line) => exactOf(line).map((suggestion) => ({ line, suggestion }))));
const possible = computed<Pending[]>(() => open.value.flatMap((line) => line.suggestions.filter((s) => s.confidence === "possible").map((suggestion) => ({ line, suggestion }))));
/** 還沒對上、後端給了處理按鈕的明細。 */
const todo = computed(() => open.value.filter((l) => (l.actions ?? []).length > 0));

/**
 * 一筆明細只有一個 `exact` 建議、而且後端標了 `preselected`（同一筆帳款沒有更早的明細也要用）時預設勾選；
 * 有好幾個時讓使用者自己挑一個。沿用前一次的選擇（見 `Choice`）。
 */
function mergeChoices(out: BankStatementOut, prev: Map<string, Choice>): Map<string, Choice> {
  const next = new Map<string, Choice>();
  for (const l of out.lines) {
    if (l.status !== "unmatched") continue;
    const ids = exactOf(l).map((s) => s.id);
    if (!ids.length) continue;
    const old = prev.get(l.id);
    if (old && ids.every((id) => old.seen.has(id)) && (old.pick === null || ids.includes(old.pick))) next.set(l.id, old);
    else {
      const only = ids.length === 1 ? exactOf(l)[0] : null;
      next.set(l.id, { pick: only && only.preselected !== false ? only.id : null, seen: new Set(ids) });
    }
  }
  return next;
}

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const out = await fetchStatement(id.value);
    if (mine !== seq) return;
    data.value = out;
    choices.value = mergeChoices(out, choices.value);
  } catch (err) {
    if (mine === seq) loadError.value = asApiError(err, "讀不到這份對帳單，請稍後再試。");
  }
}

const isPicked = (p: Pending) => choices.value.get(p.line.id)?.pick === p.suggestion.id;

/** 同一筆明細只能選一個建議（多個時畫面是單選）。 */
function setPick(line: BankLineOut, suggestionId: string | null): void {
  const next = new Map(choices.value);
  next.set(line.id, { pick: suggestionId, seen: new Set(exactOf(line).map((s) => s.id)) });
  choices.value = next;
}

const pickedExact = computed(() => exact.value.filter(isPicked).map((p) => p.suggestion.id));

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

/** 整份對帳單的按鈕：目前只有 `rematch`（重新比對），不認得的動詞不顯示。 */
const STATEMENT_VERBS: Record<string, (statementId: string) => string> = { rematch: RECON_API.rematch };
const statementActions = computed(() => (data.value?.actions ?? []).filter((a) => a.verb in STATEMENT_VERBS));

async function runStatement(verb: string, label: string): Promise<void> {
  const url = STATEMENT_VERBS[verb];
  if (!url || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", url(id.value), {}, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  notice.value = `已完成：${label}。`;
  await load();
}

/** 已處理的明細有後端給的按鈕時（例如「取消處理」）在全部明細裡顯示。 */
const doneActions = (l: BankLineOut) => l.status !== "unmatched" && (l.actions ?? []).length > 0;
const anyDoneActions = computed(() => lines.value.some(doneActions));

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
        <div v-if="statementActions.length" class="ppage__actions" data-testid="bank-statement-actions">
          <button
            v-for="a in statementActions"
            :key="a.verb"
            type="button"
            class="btn btn--sm"
            :title="a.hint ?? undefined"
            :disabled="store.busy"
            :data-testid="`bank-statement-${a.verb}`"
            @click="runStatement(a.verb, a.label)"
          >
            {{ a.label }}
          </button>
        </div>
        <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
        <PlainError :error="error" testid="bank-statement-error" />
      </section>

      <section v-if="exact.length" class="ppage__section" data-testid="recon-exact">
        <h2 class="ppage__section-title">系統找到的對應</h2>
        <p class="ppage__lead">每一筆的理由寫在下面。看一下沒問題，就整批確認；不對的取消勾選。</p>
        <ul class="ppage__list">
          <li v-for="l in exactLines" :key="l.id" class="ppage__row recon-group" :data-testid="`recon-exact-line-${l.id}`">
            <span class="ppage__meta recon-group__line">{{ brief(l) }}</span>
            <template v-if="exactOf(l).length === 1">
              <label v-for="sg in exactOf(l)" :key="sg.id" class="ppage__check recon-pick">
                <input type="checkbox" :checked="isPicked({ line: l, suggestion: sg })" :data-testid="`recon-pick-${sg.id}`" @change="setPick(l, ($event.target as HTMLInputElement).checked ? sg.id : null)" />
                <span class="ppage__main">
                  <span class="ppage__name">{{ sg.label }}</span>
                  <span class="ppage__meta">{{ sg.reason }}</span>
                </span>
              </label>
            </template>
            <fieldset v-else class="recon-choices">
              <legend class="ppage__meta">這筆有 {{ exactOf(l).length }} 個可能的對應，請選一個：</legend>
              <label v-for="sg in exactOf(l)" :key="sg.id" class="ppage__check recon-pick">
                <input type="radio" :name="`recon-${l.id}`" :checked="isPicked({ line: l, suggestion: sg })" :data-testid="`recon-pick-${sg.id}`" @change="setPick(l, sg.id)" />
                <span class="ppage__main">
                  <span class="ppage__name">{{ sg.label }}</span>
                  <span class="ppage__meta">{{ sg.reason }}</span>
                </span>
              </label>
              <label class="ppage__check recon-pick">
                <input type="radio" :name="`recon-${l.id}`" :checked="!choices.get(l.id)?.pick" :data-testid="`recon-pick-none-${l.id}`" @change="setPick(l, null)" />
                <span class="ppage__main">都不是</span>
              </label>
            </fieldset>
          </li>
        </ul>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy || !pickedExact.length" data-testid="recon-confirm-all" @click="confirm(pickedExact)">全部確認（{{ pickedExact.length }} 筆）</button>
        </div>
      </section>

      <section v-if="possible.length" class="ppage__section" data-testid="recon-possible">
        <h2 class="ppage__section-title">可能是，要你確認</h2>
        <p class="ppage__lead">系統不確定是不是這一筆，請看過理由再一筆一筆確認。</p>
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
        <p v-if="!open.length" class="ppage__empty">都處理好了。</p>
        <p v-else-if="!todo.length" class="ppage__meta">剩下的明細都有上面的對應，確認後就處理好了。</p>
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
                <th v-if="anyDoneActions">處理</th>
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
                <td v-if="anyDoneActions">
                  <BankLineActions v-if="doneActions(l)" :line="l" :bank-account-id="head.bank_account_id" @done="lineDone" />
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
.recon-group {
  flex-direction: column;
  align-items: stretch;
  gap: 4px;
}
.recon-choices {
  display: grid;
  gap: 4px;
  border: 0;
  margin: 0;
  padding: 0;
}
</style>
