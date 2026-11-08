<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../../api/client";
import type { AccAction, AgingOut, AgingRow, StatementOut } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import PageHead from "../../../shared/PageHead.vue";
import { asApiError } from "../components/accountingApi";
import PlainError from "../components/PlainError.vue";
import { todayTaipei, yuan } from "../components/voucherApi";
import { fetchAging, fetchStatement } from "./moneyApi";
import "./money.css";

/**
 * 欠款：「客戶欠我們」與「我們欠供應商」兩個頁籤，依帳齡分欄並加總；逾期的金額醒目顯示。
 * 每列可以點開對帳單。「我們欠供應商」要能看採購（`purchasing:read`），業務只看得到客戶的。
 * 新增收款、付款的按鈕只照帳齡輸出的 `create_actions`（後端依權限給）。
 */
type Side = "ar" | "ap";
const store = useWorkspaceStore();
const perms = computed(() => new Set(store.companyView?.permissions ?? []));
const tabs = computed(() => {
  const out: { key: Side; label: string }[] = [{ key: "ar", label: "客戶欠我們" }];
  if (perms.value.has("purchasing:read")) out.push({ key: "ap", label: "我們欠供應商" });
  return out;
});
const tab = ref<Side>("ar");
const asOf = ref(todayTaipei());
const data = shallowRef<AgingOut | null>(null);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
let seq = 0;

/** 帳齡欄位（後端的欄位鍵）與欄名；「未到期」以外的都是逾期。 */
const COLUMNS: { key: "current" | "d1_30" | "d31_60" | "d61_90" | "d90_plus"; label: string; overdue: boolean }[] = [
  { key: "current", label: "還沒到期", overdue: false },
  { key: "d1_30", label: "逾期 1–30 天", overdue: true },
  { key: "d31_60", label: "逾期 31–60 天", overdue: true },
  { key: "d61_90", label: "逾期 61–90 天", overdue: true },
  { key: "d90_plus", label: "逾期超過 90 天", overdue: true },
];

async function load(): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = null;
  open.value = null;
  try {
    const res = await fetchAging(tab.value, asOf.value);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      loadError.value = asApiError(err, "讀不到欠款資料，請稍後再試。");
    }
  } finally {
    if (mine === seq) loading.value = false;
  }
}

const createActions = computed<AccAction[]>(() => (data.value?.create_actions ?? []).filter((a) => a.verb === "create" && a.to));

/* ── 對帳單 ─────────────────────────── */
const open = ref<string | null>(null);
const statement = shallowRef<StatementOut | null>(null);
const statementError = ref<ApiError | null>(null);
let stSeq = 0;
const rowKey = (r: AgingRow) => `${r.party_kind}:${r.party_id}`;

async function toggle(r: AgingRow): Promise<void> {
  const key = rowKey(r);
  if (open.value === key) {
    open.value = null;
    return;
  }
  open.value = key;
  statement.value = null;
  statementError.value = null;
  const mine = ++stSeq;
  try {
    const res = await fetchStatement(tab.value, r.party_kind, r.party_id);
    if (mine === stSeq) statement.value = res;
  } catch (err) {
    if (mine === stSeq) statementError.value = asApiError(err, "讀不到對帳單，請稍後再試。");
  }
}

async function selectTab(i: number): Promise<void> {
  const list = tabs.value;
  const next = list[(i + list.length) % list.length];
  tab.value = next.key;
  await nextTick();
  document.getElementById(`balances-tab-${next.key}`)?.focus();
}
function onKey(e: KeyboardEvent): void {
  const i = tabs.value.findIndex((t) => t.key === tab.value);
  const moves: Record<string, number> = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.value.length - 1 };
  if (!(e.key in moves)) return;
  e.preventDefault();
  void selectTab(moves[e.key]);
}

watch(tab, () => void load());
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-balances">
    <PageHead code="AR" title="欠款" lead="誰還沒付錢、我們還沒付誰，依拖了多久分開列出。點名字可以看對帳單。">
      <RouterLink to="/erp/money/checks" class="btn">支票</RouterLink>
      <RouterLink v-for="a in createActions" :key="a.to!" :to="a.to!" class="btn btn--primary" data-testid="balances-create">{{ a.label }}</RouterLink>
    </PageHead>

    <div class="bal-tabs" role="tablist" aria-label="欠款種類" data-testid="balances-tabs" @keydown="onKey">
      <button
        v-for="t in tabs"
        :id="`balances-tab-${t.key}`"
        :key="t.key"
        type="button"
        role="tab"
        class="btn btn--sm"
        :class="{ 'btn--primary': tab === t.key }"
        :aria-selected="tab === t.key ? 'true' : 'false'"
        aria-controls="balances-panel"
        :tabindex="tab === t.key ? 0 : -1"
        :data-testid="`balances-tab-${t.key}`"
        @click="tab = t.key"
      >
        {{ t.label }}
      </button>
    </div>

    <section id="balances-panel" class="ppage__section" role="tabpanel" :aria-labelledby="`balances-tab-${tab}`">
      <form class="ppage__inline" novalidate @submit.prevent="load">
        <label class="field">
          <span class="field__label">算到哪一天</span>
          <input v-model="asOf" type="date" data-testid="balances-as-of" />
        </label>
        <button type="submit" class="btn" :disabled="loading">重新計算</button>
      </form>
      <PlainError :error="loadError" testid="balances-error" />
      <p v-if="data && data.rows.length === 0" class="ppage__empty" data-testid="balances-empty">{{ tab === "ar" ? "目前沒有客戶欠款。" : "目前沒有欠供應商的錢。" }}</p>
      <div v-if="data && data.rows.length" class="money-table-wrap">
        <table class="money-table" data-testid="balances-table">
          <thead>
            <tr>
              <th scope="col">{{ tab === "ar" ? "客戶" : "供應商" }}</th>
              <th v-for="c in COLUMNS" :key="c.key" scope="col">{{ c.label }}</th>
              <th scope="col">合計</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="r in data.rows" :key="rowKey(r)">
              <tr :data-testid="`balances-row-${r.party_id}`">
                <td>
                  <button type="button" class="btn btn--sm btn--ghost" :aria-expanded="open === rowKey(r) ? 'true' : 'false'" :data-testid="`balances-statement-${r.party_id}`" @click="toggle(r)">{{ r.name }}</button>
                </td>
                <td v-for="c in COLUMNS" :key="c.key" class="num" :class="{ 'money-overdue': c.overdue && r[c.key] > 0 }">{{ r[c.key] ? yuan(r[c.key]) : "—" }}</td>
                <td class="num">{{ yuan(r.total) }}</td>
              </tr>
              <tr v-if="open === rowKey(r)">
                <td :colspan="COLUMNS.length + 2" class="bal-statement" :data-testid="`statement-${r.party_id}`">
                  <PlainError :error="statementError" testid="statement-error" />
                  <p v-if="!statement && !statementError" class="ppage__meta">讀取中…</p>
                  <template v-if="statement">
                    <p class="ppage__meta">期初 <span class="num">{{ yuan(statement.opening) }}</span> 元</p>
                    <table class="money-table">
                      <thead>
                        <tr><th scope="col">日期</th><th scope="col">單號</th><th scope="col">種類</th><th scope="col">金額</th><th scope="col">餘額</th></tr>
                      </thead>
                      <tbody>
                        <tr v-for="(s, i) in statement.rows" :key="i">
                          <td>{{ s.date }}</td>
                          <td>{{ s.doc_no }}</td>
                          <td>{{ s.kind }}</td>
                          <td class="num">{{ yuan(s.amount) }}</td>
                          <td class="num">{{ yuan(s.balance) }}</td>
                        </tr>
                      </tbody>
                    </table>
                    <p class="ppage__meta">期末 <span class="num">{{ yuan(statement.closing) }}</span> 元</p>
                  </template>
                </td>
              </tr>
            </template>
          </tbody>
          <tfoot>
            <tr data-testid="balances-totals">
              <td>合計</td>
              <td v-for="c in COLUMNS" :key="c.key" class="num" :class="{ 'money-overdue': c.overdue && data.totals[c.key] > 0 }">{{ yuan(data.totals[c.key]) }}</td>
              <td class="num">{{ yuan(data.totals.total) }}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
<style scoped>
.bal-tabs {
  display: flex;
  gap: 8px;
}
.bal-statement {
  text-align: left !important;
  white-space: normal !important;
  background: color-mix(in srgb, var(--accent) 5%, transparent);
}
</style>
