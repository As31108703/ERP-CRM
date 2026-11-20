<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccountOut, BookOut } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { ERP_ROUTES } from "../../shared/production/routes";
import AccountPicker from "./components/AccountPicker.vue";
import { asApiError } from "./components/accountingApi";
import { BOOK_KINDS, type BookKind, cellText, exportName, fetchBook, LEDGER_API, type Query, withQuery } from "./components/ledgerApi";
import PartyPicker from "./components/PartyPicker.vue";
import PlainError from "./components/PlainError.vue";
import { todayTaipei } from "./components/voucherApi";
import "./money/money.css";

/**
 * 帳簿：日記簿（依日期列出全部傳票）、總分類帳（一個科目的期初、每筆發生、累計餘額）、
 * 明細分類帳（一個科目再依往來對象；銀行帳戶就選它的銀行科目）。網址 `/erp/accounting/books/:kind`。
 * 欄名與期初、期末列都由後端給；有傳票的列可以點到傳票，再從傳票點到業務單據。
 * 另列子專案 2 的存貨明細帳、在製品明細帳、生產日報表入口（公司有啟用該模組、也有權限時才顯示）。
 */
const KINDS: Record<BookKind, { title: string; needsAccount: boolean }> = {
  journal: { title: "日記簿", needsAccount: false },
  general: { title: "總分類帳", needsAccount: true },
  subsidiary: { title: "明細分類帳", needsAccount: true },
};
/** 子專案 2 的帳簿（`ERP_ROUTES` 的路由名稱）。 */
const OTHER_BOOKS = ["erp-inv-ledger", "erp-mfg-wip-ledger", "erp-mfg-daily-report"];

const route = useRoute();
const store = useWorkspaceStore();
const { can } = usePermissions();

const kind = computed<BookKind>(() => {
  const k = String(route.params.kind ?? "");
  return (BOOK_KINDS as readonly string[]).includes(k) ? (k as BookKind) : "journal";
});
const needsAccount = computed(() => KINDS[kind.value].needsAccount);

const others = computed(() =>
  OTHER_BOOKS.map((name) => ERP_ROUTES.find((r) => r.name === name)).filter(
    (r): r is (typeof ERP_ROUTES)[number] => !!r && (r.module === undefined || (store.companyView?.modules ?? []).includes(r.module)) && can(r.permission),
  ),
);

/* ── 篩選 ─────────────────────────── */
const from = ref(`${todayTaipei().slice(0, 8)}01`);
const to = ref(todayTaipei());
const accountId = ref<string | null>(null);
const account = shallowRef<AccountOut | null>(null);
const partyKind = ref<"customer" | "supplier">("customer");
const partyId = ref<string | null>(null);
const applied = ref<Query | null>(null);

const data = shallowRef<BookOut | null>(null);
const error = ref<ApiError | null>(null);
const loading = ref(false);
const exportError = ref("");
const exportNotice = ref("");
let seq = 0;

function build(): Query | null {
  if (needsAccount.value && !accountId.value) return null;
  const q: Query = [];
  if (needsAccount.value) q.push(["account_id", accountId.value]);
  if (kind.value === "subsidiary" && account.value?.requires_party && partyId.value) {
    q.push(["party_kind", partyKind.value], ["party_id", partyId.value]);
  }
  q.push(["from", from.value], ["to", to.value]);
  return q;
}

async function load(): Promise<void> {
  const q = applied.value;
  const mine = ++seq;
  error.value = null;
  if (!q) {
    data.value = null;
    loading.value = false;
    return;
  }
  loading.value = true;
  try {
    const res = await fetchBook(kind.value, q);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      error.value = asApiError(err, "讀不到帳簿，請稍後再試。");
    }
  } finally {
    if (mine === seq) loading.value = false;
  }
}

function apply(): void {
  applied.value = build();
  void load();
}

function pickAccount(a: AccountOut | null): void {
  account.value = a;
  partyId.value = null;
}

// 換帳簿種類：清掉上一種的結果；日記簿不必選科目，直接讀
watch(
  kind,
  () => {
    data.value = null;
    exportError.value = "";
    exportNotice.value = "";
    apply();
  },
  { immediate: true },
);

async function exportAs(format: "xlsx" | "pdf"): Promise<void> {
  const q = applied.value;
  if (!q) return;
  exportError.value = "";
  exportNotice.value = "";
  const name = exportName(data.value?.title ?? KINDS[kind.value].title, data.value?.period_label ?? "", format);
  exportError.value = (await downloadFile(withQuery(LEDGER_API.book(kind.value), q, format), name)) ?? "";
}

/** 日記簿另外可以下載同一段期間的傳票明細 CSV（一列一筆明細，給記帳士的軟體匯入）。 */
async function exportCsv(encoding: "utf-8-sig" | "cp950"): Promise<void> {
  if (!applied.value) return;
  exportError.value = "";
  exportNotice.value = "";
  const name = `傳票明細_${from.value}_${to.value}${encoding === "cp950" ? "_Big5" : ""}.csv`;
  exportError.value = (await downloadFile(LEDGER_API.vouchersCsv(from.value, to.value, encoding), name, (headers) => {
    exportNotice.value = encodingNotice(headers);
  })) ?? "";
}

/** Big5 版有字被換成「？」時，後端在 `X-Encoding-Notice` 給說明（百分比編碼的 UTF-8），照登。 */
function encodingNotice(headers: Headers): string {
  const raw = headers.get("X-Encoding-Notice");
  if (!raw) return "";
  try {
    return decodeURIComponent(raw);
  } catch {
    return "";
  }
}

const voucherPath = (id: string) => `/erp/accounting/vouchers/${encodeURIComponent(id)}`;
</script>

<template>
  <div class="ppage" data-testid="page-books">
    <PageHead code="BOOK" title="帳簿" lead="日記簿依日期列出每一張傳票；總分類帳與明細分類帳看一個科目的每筆進出與餘額。" />
    <nav class="books-tabs" aria-label="帳簿種類">
      <RouterLink
        v-for="k in BOOK_KINDS"
        :key="k"
        :to="`/erp/accounting/books/${k}`"
        class="btn btn--sm"
        :class="{ 'btn--primary': kind === k }"
        :aria-current="kind === k ? 'page' : undefined"
        :data-testid="`book-tab-${k}`"
      >
        {{ KINDS[k].title }}
      </RouterLink>
    </nav>
    <section v-if="others.length" class="ppage__section" data-testid="books-other">
      <h2 class="ppage__section-title">其他帳簿</h2>
      <p class="books-tabs">
        <RouterLink v-for="r in others" :key="r.name" :to="{ name: r.name }" class="btn btn--sm btn--ghost">{{ r.title }}</RouterLink>
      </p>
    </section>

    <section class="ppage__section">
      <form class="ppage__inline books-filters" novalidate data-testid="report-filters" @submit.prevent="apply">
        <div v-if="needsAccount" class="field books-account">
          <span class="field__label">科目</span>
          <AccountPicker v-model="accountId" testid="book-account" @pick="pickAccount" />
        </div>
        <div v-if="kind === 'subsidiary' && account?.requires_party" class="field">
          <span class="field__label">往來對象（不選就是全部）</span>
          <PartyPicker v-model="partyId" v-model:kind="partyKind" testid="book-party" />
        </div>
        <label class="field">
          <span class="field__label">從哪一天</span>
          <input v-model="from" type="date" data-testid="book-from" />
        </label>
        <label class="field">
          <span class="field__label">到哪一天</span>
          <input v-model="to" type="date" data-testid="book-to" />
        </label>
        <button type="submit" class="btn" :disabled="loading">查詢</button>
      </form>
      <div v-if="applied" class="books-tabs">
        <button type="button" class="btn btn--sm" data-testid="book-xlsx" @click="exportAs('xlsx')">匯出 Excel</button>
        <button type="button" class="btn btn--sm" data-testid="book-pdf" @click="exportAs('pdf')">匯出 PDF</button>
        <template v-if="kind === 'journal'">
          <button type="button" class="btn btn--sm" data-testid="book-vouchers-csv" @click="exportCsv('utf-8-sig')">傳票明細 CSV</button>
          <button type="button" class="btn btn--sm btn--ghost" data-testid="book-vouchers-csv-big5" @click="exportCsv('cp950')">傳票明細 CSV（Big5）</button>
        </template>
      </div>
      <p v-if="exportError" class="ppage__error" role="alert" data-testid="book-export-error">{{ exportError }}</p>
      <p v-if="exportNotice" class="ppage__meta" role="status" data-testid="book-export-notice">{{ exportNotice }}</p>
      <p v-if="needsAccount && !applied" class="ppage__empty" data-testid="book-need-account">先選一個科目，再按「查詢」。</p>
      <PlainError :error="error" testid="book-error" />
      <template v-if="data">
        <h2 class="ppage__section-title" data-testid="book-title">
          {{ data.title }}<span v-if="data.period_label" class="books-period">{{ data.period_label }}</span>
        </h2>
        <p v-if="data.rows.length === 0" class="ppage__empty" data-testid="book-empty">這段期間沒有資料。</p>
        <div v-else class="money-table-wrap">
          <table class="money-table books-table" data-testid="book-table">
            <thead>
              <tr>
                <th v-for="c in data.columns" :key="c.key" scope="col" :class="{ num: c.numeric }">{{ c.label }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, i) in data.rows" :key="i">
                <td v-for="c in data.columns" :key="c.key" :class="{ num: c.numeric }">
                  <RouterLink v-if="c.link && r.voucher_id" :to="voucherPath(r.voucher_id)">{{ cellText(r.cells[c.key], c.numeric) }}</RouterLink>
                  <template v-else>{{ cellText(r.cells[c.key], c.numeric) }}</template>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.books-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0;
}
.books-filters {
  align-items: end;
}
.books-account {
  min-width: min(100%, 320px);
}
.books-period {
  margin-left: 10px;
  font-size: 0.9rem;
  font-weight: normal;
  color: var(--ink-dim);
}
.books-table th,
.books-table td {
  text-align: left;
  white-space: normal;
}
.books-table .num {
  text-align: right;
  white-space: nowrap;
}
.books-table a {
  color: var(--accent);
}
</style>
