<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { EinvListItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchInvoices, fetchSummary, invoicePath, PERIOD_RE, periodLabel, periodsFrom, taipeiDate, yuan } from "./api";
import AttentionTab from "./AttentionTab.vue";
import { countdownText } from "./countdown";
import "./einvoice.css";

/**
 * 發票清單（預設本期）與「需要處理」分頁（`?tab=attention`）。狀態徽章照後端的 `status_label`，
 * 有折讓的寫「已折讓 N 元」；模擬加值中心開的加「模擬」標籤與「不是真的發票」。
 * 期別可以用網址指定（`?period=11512`）；剛好是本期時當成「本期」。營業稅頁連過來時帶 `?vat_period=`
 * （營業稅期，按月申報可能是單數月），清單照營業稅期讀，期別下拉換成「回營業稅」與「改看發票期別」。760px 以下清單改成卡片。
 * 期別一律以網址為準：網址拿掉 `period`／`vat_period`（例如從選單點「發票」）就回到本期；換期別時寫回網址，
 * 上一頁與分享的連結都留得住。換期別讀取中時舊清單淡化並標「讀取中…」。
 * 「需要處理」分頁的筆數在打開清單時就從首頁摘要（`summary.attention_count`）讀一次；點開分頁後以清單的 `count` 為準。
 * 搜尋字要按「查詢」才套用，「載入更多」只用已套用的搜尋字。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();

const tab = computed(() => (route.query.tab === "attention" ? "attention" : "list"));
const q = ref("");
/** 目前清單用的搜尋字（按「查詢」時才更新；載入更多也用它）。 */
const appliedQ = ref("");
const items = ref<EinvListItem[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");
const attentionCount = ref<number | null>(null);
const now = ref(new Date());
const canIssue = computed(() => (store.companyView?.permissions ?? []).includes("einvoice:issue"));
let seq = 0;

/** 網址帶的期別；剛好是本期時用「本期」（空字串，由後端決定本期），下拉選單不會出現兩個本期。 */
function fromQuery(value: unknown): string {
  if (typeof value !== "string") return "";
  return value === periodsFrom(new Date(), 1, -1)[0] ? "" : value;
}
const vatOf = (value: unknown): string => (typeof value === "string" ? value : "");
const period = ref(fromQuery(route.query.period));
/** 營業稅頁連過來的營業稅期（`?vat_period=`）；選了發票期別就不再用它。 */
const vatPeriod = ref(vatOf(route.query.vat_period));

/** 本期與前五期（以臺灣日期計算）；第一個是「本期」，不帶期別參數，由後端決定本期。 */
const periods = computed(() => {
  const out = periodsFrom(now.value, 6, -1).map((code, i) => ({ value: i === 0 ? "" : code, label: i === 0 ? `本期（${periodLabel(code)}）` : periodLabel(code) }));
  if (period.value && !out.some((o) => o.value === period.value) && PERIOD_RE.test(period.value)) out.push({ value: period.value, label: periodLabel(period.value) });
  return out;
});

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  error.value = "";
  if (!more) cursor.value = null;
  try {
    const page = await fetchInvoices({ period: period.value || undefined, vat_period: vatPeriod.value || undefined, q: appliedQ.value, cursor: more ? cursor.value : null });
    if (mine !== seq) return;
    items.value = more ? [...items.value, ...page.items] : page.items;
    cursor.value = page.next_cursor;
    now.value = new Date();
  } catch (err) {
    if (mine === seq) error.value = erpErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

/** 按「查詢」：套用搜尋字，從第一頁重新讀。 */
function search(): void {
  appliedQ.value = q.value.trim();
  void load();
}

/** 「需要處理」的筆數先從首頁摘要讀（不用點開分頁就看得到）；讀不到就等分頁自己報。 */
async function loadCount(): Promise<void> {
  try {
    const summary = await fetchSummary();
    if (attentionCount.value === null && typeof summary.attention_count === "number") attentionCount.value = summary.attention_count;
  } catch {
    // 只是分頁上的數字：讀不到就不顯示
  }
}

/** 不再照營業稅期看：回到發票期別（本期）。 */
function leaveVatPeriod(): void {
  vatPeriod.value = "";
  void router.replace({ query: { ...route.query, vat_period: undefined } });
  void load();
}

function setTab(next: "list" | "attention"): void {
  void router.replace({ query: { ...route.query, tab: next === "attention" ? "attention" : undefined } });
}

function issuedOn(iso: string | null): string {
  return taipeiDate(iso) || "尚未開立";
}

/** 換期別：寫回網址（本期不帶參數），再重新讀取。 */
function choosePeriod(): void {
  void router.replace({ query: { ...route.query, period: period.value || undefined } });
  void load();
}

/** 網址的期別變了（上一頁、從選單點「發票」拿掉參數、營業稅頁連過來）：兩個期別都照網址，沒帶就是空的。 */
watch(
  () => [route.query.period, route.query.vat_period] as const,
  ([p, v]) => {
    const nextPeriod = fromQuery(p);
    const nextVat = vatOf(v);
    if (nextPeriod === period.value && nextVat === vatPeriod.value) return;
    period.value = nextPeriod;
    vatPeriod.value = nextVat;
    void load();
  },
);
onMounted(() => {
  void load();
  void loadCount();
});
</script>

<template>
  <div class="ppage" data-testid="page-einv-invoices">
    <PageHead code="EIV" title="發票" lead="開出的電子發票。有問題的發票在「需要處理」，每一筆都寫了原因與下一步。">
      <RouterLink v-if="canIssue" to="/erp/einvoice/issue" class="btn btn--primary" data-testid="einv-issue-link">手動開立</RouterLink>
    </PageHead>

    <div class="einv-tabs" role="tablist">
      <button type="button" role="tab" class="btn btn--sm" :class="{ 'btn--primary': tab === 'list' }" :aria-selected="tab === 'list'" data-testid="einv-tab-list" @click="setTab('list')">發票</button>
      <button type="button" role="tab" class="btn btn--sm" :class="{ 'btn--primary': tab === 'attention' }" :aria-selected="tab === 'attention'" data-testid="einv-tab-attention" @click="setTab('attention')">
        需要處理<template v-if="attentionCount !== null">（{{ attentionCount }}）</template>
      </button>
    </div>

    <section v-if="tab === 'attention'" class="ppage__section">
      <AttentionTab @loaded="attentionCount = $event" />
    </section>

    <section v-else class="ppage__section">
      <form class="einv-filters" role="search" @submit.prevent="search">
        <p v-if="vatPeriod" class="einv-vat" data-testid="einv-vat-period">
          正在看營業稅頁那一期開出的發票。
          <RouterLink :to="`/erp/accounting/vat/${encodeURIComponent(vatPeriod)}`" class="btn btn--sm">回營業稅</RouterLink>
          <button type="button" class="btn btn--sm" data-testid="einv-vat-leave" @click="leaveVatPeriod">改看發票期別</button>
        </p>
        <label v-else class="field">
          <span class="field__label">期別</span>
          <select v-model="period" data-testid="einv-period" @change="choosePeriod">
            <option v-for="p in periods" :key="p.value" :value="p.value">{{ p.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">找發票（號碼、統編、來源單號）</span>
          <input v-model="q" type="search" maxlength="50" data-testid="einv-q" />
        </label>
        <button type="submit" class="btn" :disabled="loading" data-testid="einv-search">查詢</button>
      </form>

      <p v-if="error" class="ppage__error" role="alert" data-testid="einv-list-error">{{ error }}</p>
      <p v-else-if="loading" class="ppage__meta" role="status" data-testid="einv-loading">讀取中…</p>
      <p v-else-if="!items.length" class="ppage__empty" data-testid="einv-empty">{{ appliedQ ? "找不到符合的發票。" : "這一期還沒有發票。" }}</p>

      <table v-if="items.length" class="einv-table einv-table--cards" :class="{ 'einv-table--stale': loading }" :aria-busy="loading" data-testid="einv-list">
        <thead>
          <tr><th>號碼</th><th>開立日期</th><th>買方</th><th class="num">金額（元）</th><th>狀態</th></tr>
        </thead>
        <tbody>
          <tr v-for="inv in items" :key="inv.id" data-testid="einv-row">
            <td data-label="號碼">
              <RouterLink :to="invoicePath(inv.id)" data-testid="einv-row-link">{{ inv.number ?? "尚未配號" }}</RouterLink>
              <template v-if="inv.simulated">
                <span class="einv-tag" data-testid="einv-row-simulated">模擬</span>
                <span class="einv-sub">不是真的發票</span>
              </template>
              <span v-if="inv.source?.doc_no" class="einv-sub">{{ inv.source.doc_no }}</span>
            </td>
            <td data-label="開立日期">{{ issuedOn(inv.issued_at) }}</td>
            <td data-label="買方">{{ inv.buyer_label }}</td>
            <td data-label="金額" class="num">
              {{ yuan(inv.total_amount) }}
              <span v-if="inv.allowance_total" class="einv-sub" data-testid="einv-row-allowed">已折讓 {{ yuan(inv.allowance_total) }} 元</span>
            </td>
            <td data-label="狀態">
              <span class="einv-badge" :data-status="inv.status" data-testid="einv-row-status">{{ inv.status_label }}</span>
              <span v-if="inv.deadline_at" class="einv-sub">存證{{ countdownText(inv.deadline_at, now) }}</span>
            </td>
          </tr>
        </tbody>
      </table>
      <button v-if="cursor" type="button" class="btn ppage__more" :disabled="loading" data-testid="einv-more" @click="load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
