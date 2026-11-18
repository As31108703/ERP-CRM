<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { EinvListItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fetchInvoices, invoicePath, yuan } from "./api";
import AttentionTab from "./AttentionTab.vue";
import { countdownText } from "./countdown";
import "./einvoice.css";

/**
 * 發票清單（預設本期）與「需要處理」分頁（`?tab=attention`）。狀態徽章照後端的 `status_label`，
 * 有折讓的寫「已折讓 N 元」；模擬加值中心開的加「模擬」標籤與「不是真的發票」。
 * 期別可以用網址指定（`?period=11512`，例如營業稅頁連過來）。760px 以下清單改成卡片。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();

const tab = computed(() => (route.query.tab === "attention" ? "attention" : "list"));
const period = ref(typeof route.query.period === "string" ? route.query.period : "");
const q = ref("");
const items = ref<EinvListItem[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");
const attentionCount = ref<number | null>(null);
const now = ref(new Date());
const canIssue = computed(() => (store.companyView?.permissions ?? []).includes("einvoice:issue"));
let seq = 0;

/** 期別（雙月）：民國年加雙月的第二個月，例如 115 年 11–12 月是 `11512`。 */
const PERIOD_RE = /^(\d{3})(0[2468]|1[02])$/;
function periodLabel(code: string): string {
  const m = PERIOD_RE.exec(code);
  if (!m) return code;
  const end = Number(m[2]);
  return `${Number(m[1])}年${end - 1}-${end}月`;
}
function periodCode(rocYear: number, month: number): string {
  const end = month % 2 === 0 ? month : month + 1;
  return `${rocYear}${String(end).padStart(2, "0")}`;
}
/** 本期與前五期（以臺灣日期計算）；第一個是「本期」，不帶期別參數，由後端決定本期。 */
const periods = computed(() => {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "numeric" }).formatToParts(now.value);
  let year = Number(parts.find((p) => p.type === "year")?.value) - 1911;
  let month = Number(parts.find((p) => p.type === "month")?.value);
  const out: { value: string; label: string }[] = [];
  for (let i = 0; i < 6; i++) {
    const code = periodCode(year, month);
    out.push({ value: i === 0 ? "" : code, label: i === 0 ? `本期（${periodLabel(code)}）` : periodLabel(code) });
    month -= 2;
    if (month < 1) {
      month += 12;
      year -= 1;
    }
  }
  if (period.value && !out.some((o) => o.value === period.value) && PERIOD_RE.test(period.value)) out.push({ value: period.value, label: periodLabel(period.value) });
  return out;
});

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  error.value = "";
  try {
    const page = await fetchInvoices({ period: period.value || undefined, q: q.value, cursor: more ? cursor.value : null });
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

function setTab(next: "list" | "attention"): void {
  void router.replace({ query: { ...route.query, tab: next === "attention" ? "attention" : undefined } });
}

function issuedOn(iso: string | null): string {
  if (!iso) return "尚未開立";
  return new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Taipei" }).format(new Date(iso));
}

watch(period, () => void load());
watch(
  () => route.query.period,
  (value) => {
    if (typeof value === "string" && value !== period.value) period.value = value;
  },
);
onMounted(() => void load());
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
      <form class="einv-filters" role="search" @submit.prevent="load()">
        <label class="field">
          <span class="field__label">期別</span>
          <select v-model="period" data-testid="einv-period">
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
      <p v-else-if="loading && !items.length" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!items.length" class="ppage__empty" data-testid="einv-empty">這一期還沒有發票。</p>

      <table v-if="items.length" class="einv-table einv-table--cards" data-testid="einv-list">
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
