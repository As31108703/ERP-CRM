<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../../api/client";
import type { AccAction, AgingOut, AgingRow, BalancesView, StatementOut } from "../../../../api/types";
import PageHead from "../../../shared/PageHead.vue";
import { asApiError } from "../components/accountingApi";
import PlainError from "../components/PlainError.vue";
import { todayTaipei, yuan } from "../components/voucherApi";
import { fetchAging, fetchBalancesViews, fetchStatement } from "./moneyApi";
import "./money.css";

/**
 * 欠款：頁籤（例如「客戶欠我們」「我們欠供應商」）由後端依權限給（`/balances/views`），畫面只顯示收到的；
 * 帳齡欄位與欄名也來自後端（`columns`），逾期欄的金額醒目顯示。每列可以點開對帳單。
 * 新增收款、付款的按鈕只照帳齡輸出的 `create_actions`（後端依權限給）。
 */
type Side = BalancesView["key"];
const tabs = shallowRef<BalancesView[]>([]);
const viewsError = ref<ApiError | null>(null);
/** 頁籤清單讀完了（讀到空清單時顯示說明，不是一片空白）。 */
const viewsLoaded = ref(false);
const tab = ref<Side | null>(null);
const asOf = ref(todayTaipei());
const data = shallowRef<AgingOut | null>(null);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
let seq = 0;

const columns = computed(() => data.value?.columns ?? []);

async function load(): Promise<void> {
  const side = tab.value;
  if (!side) return;
  const mine = ++seq;
  loading.value = true;
  loadError.value = null;
  open.value = null;
  try {
    const res = await fetchAging(side, asOf.value);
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
    if (!tab.value) return;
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
onMounted(async () => {
  try {
    tabs.value = await fetchBalancesViews();
    tab.value = tabs.value[0]?.key ?? null;
    viewsLoaded.value = true;
  } catch (err) {
    viewsError.value = asApiError(err, "讀不到可以看的欠款種類，請稍後再試。");
  }
});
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
      <PlainError :error="viewsError" testid="balances-views-error" />
      <p v-if="viewsLoaded && !tabs.length" class="ppage__empty" data-testid="balances-no-views">目前沒有可以看的欠款。</p>
      <PlainError :error="loadError" testid="balances-error" />
      <p v-if="data && data.rows.length === 0" class="ppage__empty" data-testid="balances-empty">目前沒有欠款。</p>
      <div v-if="data && data.rows.length" class="money-table-wrap">
        <table class="money-table" data-testid="balances-table">
          <thead>
            <tr>
              <th scope="col">名稱</th>
              <th v-for="c in columns" :key="c.key" scope="col">{{ c.label }}</th>
              <th scope="col">合計</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="r in data.rows" :key="rowKey(r)">
              <tr :data-testid="`balances-row-${r.party_id}`">
                <td>
                  <button type="button" class="btn btn--sm btn--ghost" :aria-expanded="open === rowKey(r) ? 'true' : 'false'" :data-testid="`balances-statement-${r.party_id}`" @click="toggle(r)">{{ r.name }}</button>
                </td>
                <td v-for="c in columns" :key="c.key" class="num" :class="{ 'money-overdue': c.overdue && r[c.key] > 0 }">{{ r[c.key] ? yuan(r[c.key]) : "—" }}</td>
                <td class="num">{{ yuan(r.total) }}</td>
              </tr>
              <tr v-if="open === rowKey(r)">
                <td :colspan="columns.length + 2" class="bal-statement" :data-testid="`statement-${r.party_id}`">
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
              <td v-for="c in columns" :key="c.key" class="num" :class="{ 'money-overdue': c.overdue && data.totals[c.key] > 0 }">{{ yuan(data.totals[c.key]) }}</td>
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
