<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, AccountOut, VoucherOut } from "../../../api/types";
import { formatDateTime } from "../../../lib/format";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { docPath } from "../../shared/production/routes";
import { asApiError } from "./components/accountingApi";
import MoneyFlow from "./components/MoneyFlow.vue";
import PlainError from "./components/PlainError.vue";
import { loadChart } from "./components/useChart";
import { useVoucherView, type VoucherView } from "./components/useVoucherView";
import { blankLine, type EditLine, fetchPostingPeriods, type PostingPeriodOption, fetchVoucher, fromVoucherLines, type LineIn, todayTaipei, toLineIn, VOUCHER_API, yuan } from "./components/voucherApi";
import SimpleVoucherForm from "./SimpleVoucherForm.vue";
import VoucherEditor from "./VoucherEditor.vue";

/**
 * 傳票頁。第一行是後端寫好的白話摘要；下面可以切換「錢的流向」與「借貸分錄」兩種看法，
 * 後端 `nav_open_groups` 含會計的人預設看借貸分錄，其他人預設看錢的流向。按鈕與能不能修改草稿只照後端給的
 * `next_action`／`secondary_actions`（`update` 動作代表可以修改草稿）。
 * 網址是 `/new` 時是新增傳票：可以用「我不懂借貸」模式，或直接填借貸分錄。
 * 期別（跟傳票日期同一個月，或決算調整期 `yyyy13`）的選項由後端給（`GET /voucher-periods`）；
 * `?period=yyyy13` 在選項裡時預先選好，不認得的值忽略。草稿修改時保留草稿的期別。
 * 開帳傳票的沖回動作帶 `fixed_date`：日期固定，不讓使用者選。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
const defaultView = computed<VoucherView>(() => useVoucherView(store.companyView?.nav_open_groups));

const isNew = computed(() => route.name === "erp-acc-voucher-new");
const id = computed(() => (isNew.value ? null : String(route.params.id ?? "")));

/* ── 期別（後端給的選項）────────────── */
type PeriodOption = PostingPeriodOption;
const postingPeriods = shallowRef<PeriodOption[]>([]);
const newPeriod = ref("");
const draftPeriod = ref("");
/** 網址指定的期別（只接受後端選項裡有的值）。 */
function queryPeriod(): string {
  const q = route.query.period;
  const v = typeof q === "string" ? q : "";
  return postingPeriods.value.some((o) => o.value === v) ? v : "";
}
let periodsAsked = false;
/** 新增傳票或修改草稿時才讀期別選項（一次）。 */
function ensurePeriods(): void {
  if (periodsAsked) return;
  periodsAsked = true;
  fetchPostingPeriods()
    .then((items) => {
      postingPeriods.value = items;
      if (isNew.value) newPeriod.value = queryPeriod();
    })
    .catch(() => (postingPeriods.value = []));
}
/**
 * 草稿的期別不在選項裡（例如決算調整期已鎖定）時也列出來，修改時不會悄悄換掉。
 * 後端沒給這個期別的名稱，選單顯示中性的說明，不把期別代碼原樣顯示出來。
 */
const draftPeriodOptions = computed<PeriodOption[]>(() => {
  const opts = postingPeriods.value;
  const cur = draftPeriod.value;
  return cur && !opts.some((o) => o.value === cur) ? [...opts, { value: cur, label: "這張草稿原本的期別" }] : opts;
});
watch(
  () => route.query.period,
  () => {
    if (isNew.value) newPeriod.value = queryPeriod();
  },
);
watch(
  isNew,
  (n) => {
    if (!n) return;
    newPeriod.value = queryPeriod();
    ensurePeriods();
  },
  { immediate: true },
);
/** 選的期別固定了傳票日期（決算調整期）時的日期；一般月份是 null（照日期欄）。 */
const fixedDateOf = (opts: PeriodOption[], value: string): string | null => (value ? (opts.find((o) => o.value === value)?.voucher_date ?? null) : null);
const newFixedDate = computed(() => fixedDateOf(postingPeriods.value, newPeriod.value));
const draftFixedDate = computed(() => fixedDateOf(draftPeriodOptions.value, draftPeriod.value));
const withPeriod = <T extends object>(body: T, period: string): T & { period?: string } => (period ? { ...body, period } : body);

/* ── 新增 ───────────────────────────── */
const newMode = ref<"simple" | "entries">(defaultView.value === "entries" ? "entries" : "simple");
const newDate = ref(todayTaipei());
const newSummary = ref("");
const newLines = ref<EditLine[]>([blankLine(), blankLine()]);
const newError = ref<ApiError | null>(null);
/** 已經存成草稿、但過帳沒成功：不再重複建立，改請使用者打開草稿修改。 */
const createdId = ref<string | null>(null);

async function create(payload: { voucher_date: string; summary: string; lines: LineIn[] }, post: boolean): Promise<void> {
  if (store.busy || createdId.value) return;
  newError.value = null;
  const body = newFixedDate.value ? { ...payload, voucher_date: newFixedDate.value } : payload;
  const res = await store.run<{ result: string | null }>("POST", VOUCHER_API.vouchers, withPeriod(body, newPeriod.value), { localError: true });
  if (res === null) {
    newError.value = asApiError(store.lastError, store.error || "沒有存成功，請再試一次。");
    return;
  }
  const vid = res.result;
  if (!vid) {
    newError.value = asApiError(null, "已送出，但沒有收到傳票編號；請到傳票清單確認。");
    return;
  }
  if (post) {
    const ok = await store.run("POST", VOUCHER_API.action(vid, "post"), {}, { localError: true });
    if (ok === null) {
      createdId.value = vid;
      newError.value = asApiError(store.lastError, store.error || "草稿已存好，但沒有過帳成功。");
      return;
    }
  }
  await router.push(`/erp/accounting/vouchers/${encodeURIComponent(vid)}`);
}

function submitEntries(post: boolean): void {
  newError.value = null;
  if (!newSummary.value.trim()) {
    newError.value = asApiError(null, "請填寫摘要，說明這張傳票在記什麼。");
    return;
  }
  const built = toLineIn(newLines.value);
  if ("error" in built) {
    newError.value = asApiError(null, built.error);
    return;
  }
  void create({ voucher_date: newDate.value, summary: newSummary.value.trim(), lines: built.lines }, post);
}

/* ── 檢視 ───────────────────────────── */
const v = shallowRef<VoucherOut | null>(null);
/** 科目表：編輯列要不要選往來對象看科目的 `requires_party`。 */
const chart = shallowRef<AccountOut[]>([]);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const view = ref<VoucherView>(defaultView.value);

async function load(): Promise<void> {
  const vid = id.value;
  if (!vid) return;
  loadError.value = null;
  try {
    const [out, c] = await Promise.all([fetchVoucher(vid), loadChart().catch(() => [] as AccountOut[])]);
    if (vid !== id.value) return;
    chart.value = c;
    v.value = out;
    resetDraftForm(out);
    if (editable.value) ensurePeriods();
  } catch (err) {
    loadError.value = asApiError(err, "讀不到這張傳票，請稍後再試。");
  }
}

const isAuto = computed(() => v.value?.kind === "auto");
const sourcePath = computed(() => {
  const s = v.value?.source_link;
  return s ? docPath(s.kind, s.id) : null;
});
const totals = computed(() => {
  let debit = 0;
  let credit = 0;
  for (const l of v.value?.lines ?? []) {
    debit += l.debit;
    credit += l.credit;
  }
  return { debit, credit };
});
const allActions = computed<AccAction[]>(() => {
  const out: AccAction[] = [];
  if (v.value?.next_action) out.push(v.value.next_action);
  out.push(...(v.value?.secondary_actions ?? []));
  return out;
});
/** `update` 不是按鈕：它代表草稿可以修改，畫面直接顯示修改表單。 */
const actions = computed(() => allActions.value.filter((a) => a.verb !== "update"));
const voucherPath = (vid: string) => `/erp/accounting/vouchers/${encodeURIComponent(vid)}`;

/* ── 草稿修改 ───────────────────────── */
const editable = computed(() => allActions.value.some((a) => a.verb === "update"));
const draftDate = ref("");
const draftSummary = ref("");
const draftLines = ref<EditLine[]>([]);
function resetDraftForm(out: VoucherOut): void {
  draftDate.value = out.voucher_date;
  // 只有決算調整期這類「和日期不同月份」的期別要送回去；一般月份由日期決定
  draftPeriod.value = out.period && out.period !== out.voucher_date.slice(0, 7).replace("-", "") ? out.period : "";
  draftSummary.value = out.summary;
  draftLines.value = out.lines.length ? fromVoucherLines(out.lines, chart.value) : [blankLine(), blankLine()];
}
async function saveDraft(): Promise<void> {
  const cur = v.value;
  if (!cur || store.busy) return;
  error.value = null;
  notice.value = "";
  const built = toLineIn(draftLines.value);
  if ("error" in built) {
    error.value = asApiError(null, built.error);
    return;
  }
  const body = withPeriod({ voucher_date: draftFixedDate.value || draftDate.value, summary: draftSummary.value.trim(), lines: built.lines }, draftPeriod.value);
  const res = await store.run("PATCH", VOUCHER_API.voucher(cur.id), body, { localError: true, recordVersion: cur.row_version });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  notice.value = "草稿已儲存。";
  await load();
}

/* ── 按鈕（後端給的動作）──────────── */
type Panel = { kind: "reason"; action: AccAction } | { kind: "adjust"; action: AccAction };
const panel = ref<Panel | null>(null);
const reason = ref("");
const reverseDate = ref("");
const adjustLines = ref<EditLine[]>([]);
const panelError = ref<ApiError | null>(null);

function onAction(a: AccAction): void {
  error.value = null;
  notice.value = "";
  panelError.value = null;
  reason.value = "";
  reverseDate.value = "";
  if (a.verb === "adjust" && v.value) {
    adjustLines.value = fromVoucherLines(v.value.lines, chart.value);
    panel.value = { kind: "adjust", action: a };
  } else if (a.verb === "reverse" || a.verb === "void") {
    panel.value = { kind: "reason", action: a };
  } else {
    panel.value = null;
    void send(a, {});
  }
}

async function send(a: AccAction, body: Record<string, unknown>): Promise<boolean> {
  const cur = v.value;
  if (!cur || store.busy) return false;
  const res = await store.run<{ result: string | null }>("POST", VOUCHER_API.action(cur.id, a.verb), body, { localError: true, recordVersion: cur.row_version });
  if (res === null) {
    const e = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    if (panel.value) panelError.value = e;
    else error.value = e;
    return false;
  }
  panel.value = null;
  notice.value = `已完成：${a.label}。`;
  await load();
  return true;
}

function submitReason(): void {
  const p = panel.value;
  if (!p) return;
  panelError.value = null;
  if (!reason.value.trim()) {
    panelError.value = asApiError(null, `請填寫原因，${p.action.label}後會留在傳票上供日後查閱。`);
    return;
  }
  const body: Record<string, unknown> = { reason: reason.value.trim() };
  if (p.action.verb === "reverse" && reverseDate.value && !p.action.fixed_date) body.voucher_date = reverseDate.value;
  void send(p.action, body);
}

function submitAdjust(): void {
  const p = panel.value;
  if (!p) return;
  panelError.value = null;
  if (!reason.value.trim()) {
    panelError.value = asApiError(null, "請填寫調整原因，調整後會留在原傳票上供日後查閱。");
    return;
  }
  const built = toLineIn(adjustLines.value);
  if ("error" in built) {
    panelError.value = asApiError(null, built.error);
    return;
  }
  void send(p.action, { reason: reason.value.trim(), lines: built.lines });
}

// 換到另一張傳票（同一個元件會被重用）時重新讀取
watch(
  id,
  (vid) => {
    v.value = null;
    error.value = null;
    notice.value = "";
    panel.value = null;
    view.value = defaultView.value;
    if (vid) void load();
  },
  { immediate: true },
);
</script>

<template>
  <div class="ppage" data-testid="page-acc-voucher">
    <!-- 新增傳票 -->
    <template v-if="isNew">
      <PageHead code="JV" title="新增傳票" lead="不熟悉借貸時用「我不懂借貸」：只要說錢從哪裡來、用在什麼地方。" />
      <label v-if="postingPeriods.length > 1" class="field acc-v__period">
        <span class="field__label">期別</span>
        <select v-model="newPeriod" :disabled="createdId !== null" data-testid="new-period">
          <option v-for="o in postingPeriods" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
      <div class="acc-switch" role="group" aria-label="填寫方式">
        <button type="button" class="btn btn--sm" :class="{ 'btn--primary': newMode === 'simple' }" :aria-pressed="newMode === 'simple'" data-testid="voucher-mode-simple" @click="newMode = 'simple'">我不懂借貸</button>
        <button type="button" class="btn btn--sm" :class="{ 'btn--primary': newMode === 'entries' }" :aria-pressed="newMode === 'entries'" data-testid="voucher-mode-entries" @click="newMode = 'entries'">借貸分錄</button>
      </div>
      <section class="ppage__section">
        <SimpleVoucherForm v-if="newMode === 'simple'" :busy="store.busy" :disabled="createdId !== null" :fixed-date="newFixedDate" @submit="create" />
        <form v-else class="ppage__form" novalidate data-testid="entries-form" @submit.prevent="submitEntries(true)">
          <p v-if="newFixedDate" class="ppage__meta" data-testid="new-fixed-date">傳票日期：{{ newFixedDate }}（決算調整期固定是年度最後一天）</p>
          <label v-else class="field">
            <span class="field__label">日期 *</span>
            <input v-model="newDate" type="date" :disabled="createdId !== null" data-testid="new-date" />
          </label>
          <label class="field">
            <span class="field__label">摘要 *</span>
            <input v-model="newSummary" type="text" maxlength="200" :disabled="createdId !== null" data-testid="new-summary" />
          </label>
          <VoucherEditor v-model="newLines" :disabled="createdId !== null" testid="new-lines" />
          <div v-if="createdId === null" class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="new-post" @click="submitEntries(true)">存檔並過帳</button>
            <button type="button" class="btn btn--ghost" :disabled="store.busy" data-testid="new-draft" @click="submitEntries(false)">先存成草稿</button>
          </div>
        </form>
        <PlainError :error="newError" testid="voucher-new-error" />
        <p v-if="createdId" class="ppage__lead">
          <RouterLink :to="voucherPath(createdId)" data-testid="voucher-new-draft">草稿已存好，打開這張傳票修改後再過帳</RouterLink>
        </p>
      </section>
    </template>

    <!-- 檢視傳票 -->
    <template v-else>
      <p v-if="v" class="acc-v__summary" data-testid="voucher-summary">{{ v.summary }}</p>
      <PlainError :error="loadError" testid="voucher-load-error" />
      <p v-if="!v && !loadError" class="ppage__meta">讀取中…</p>
      <template v-if="v">
        <header class="acc-v__head">
          <span class="acc-v__no num" data-testid="voucher-no">{{ v.doc_no || "草稿（過帳後才有單號）" }}</span>
          <span class="badge" data-testid="voucher-status">{{ v.status_label }}</span>
          <span v-if="v.review_status_label" class="badge badge--muted" data-testid="voucher-review">{{ v.review_status_label }}</span>
          <span class="ppage__meta">{{ v.voucher_date }} · {{ v.display_type }}<template v-if="v.kind_label"> · {{ v.kind_label }}</template> · <span class="num">{{ yuan(v.total) }}</span> 元</span>
        </header>
        <ul v-if="v.warnings?.length" class="ppage__list" data-testid="voucher-warnings">
          <li v-for="w in v.warnings" :key="w.code" class="ppage__meta">{{ w.label }}</li>
        </ul>

        <dl class="acc-v__people">
          <div data-testid="voucher-prepared">
            <dt>製單</dt>
            <dd>{{ v.prepared_by.name }}<template v-if="v.prepared_at">，{{ formatDateTime(v.prepared_at) }}</template></dd>
          </div>
          <div data-testid="voucher-posted">
            <dt>過帳</dt>
            <dd>
              <template v-if="v.posted_by_name">{{ v.posted_by_name }}<template v-if="v.posted_at">，{{ formatDateTime(v.posted_at) }}</template></template>
              <template v-else>還沒過帳</template>
            </dd>
          </div>
          <div data-testid="voucher-reviewed">
            <dt>確認</dt>
            <dd>
              <template v-if="v.reviewed_by_name">{{ v.reviewed_by_name }}<template v-if="v.reviewed_at">，{{ formatDateTime(v.reviewed_at) }}</template></template>
              <template v-else>還沒有人確認</template>
            </dd>
          </div>
        </dl>

        <ul class="acc-v__links">
          <li v-if="v.source_link">
            來源單據：
            <RouterLink v-if="sourcePath" :to="sourcePath" data-testid="voucher-source">{{ v.source_link.doc_no || v.source_doc_no }}</RouterLink>
            <span v-else>{{ v.source_link.doc_no || v.source_doc_no }}</span>
          </li>
          <li v-if="v.reverses">這張是沖回 <RouterLink :to="voucherPath(v.reverses.id)">{{ v.reverses.doc_no }}</RouterLink></li>
          <li v-if="v.reversed_by">已被 <RouterLink :to="voucherPath(v.reversed_by.id)" data-testid="voucher-reversed-by">{{ v.reversed_by.doc_no }}</RouterLink> 沖回</li>
          <li v-if="v.correction_of">這張是更正 <RouterLink :to="voucherPath(v.correction_of.id)">{{ v.correction_of.doc_no }}</RouterLink></li>
          <li v-if="v.adjusted" data-testid="voucher-adjusted">已調整：{{ v.adjusted.by_name }}，{{ formatDateTime(v.adjusted.at) }}，原因：{{ v.adjusted.reason }}</li>
        </ul>

        <div class="acc-switch" role="group" aria-label="檢視方式">
          <button type="button" class="btn btn--sm" :class="{ 'btn--primary': view === 'flow' }" :aria-pressed="view === 'flow'" data-testid="voucher-view-flow" @click="view = 'flow'">錢的流向</button>
          <button type="button" class="btn btn--sm" :class="{ 'btn--primary': view === 'entries' }" :aria-pressed="view === 'entries'" data-testid="voucher-view-entries" @click="view = 'entries'">借貸分錄</button>
        </div>

        <section class="ppage__section">
          <MoneyFlow v-if="view === 'flow'" :flow="v.money_flow" testid="voucher-flow" />
          <div v-else class="acc-v__table-wrap">
            <table class="acc-v__table" data-testid="voucher-entries">
              <thead>
                <tr>
                  <th scope="col">科目</th>
                  <th scope="col">往來對象／備註</th>
                  <th scope="col" class="num">借方</th>
                  <th scope="col" class="num">貸方</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="l in v.lines" :key="l.seq" :data-testid="`voucher-line-${l.seq}`">
                  <td>
                    <span class="acc-v__acc">{{ l.account.code }} {{ l.account.name }}</span>
                    <span v-if="l.account.explanation" class="acc-v__why">{{ l.account.explanation }}</span>
                  </td>
                  <td>
                    <span v-if="l.party">{{ l.party.name }}</span>
                    <span v-if="l.memo" class="acc-v__why">{{ l.memo }}</span>
                    <span v-if="l.invoice_no" class="acc-v__why">發票 {{ l.invoice_no }}</span>
                  </td>
                  <td class="num">{{ l.debit ? yuan(l.debit) : "" }}</td>
                  <td class="num">{{ l.credit ? yuan(l.credit) : "" }}</td>
                </tr>
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row" colspan="2">合計</th>
                  <td class="num">{{ yuan(totals.debit) }}</td>
                  <td class="num">{{ yuan(totals.credit) }}</td>
                </tr>
              </tfoot>
            </table>
          </div>
        </section>

        <p v-if="notice" class="acc-notice" role="status" data-testid="voucher-notice">{{ notice }}</p>
        <PlainError :error="error" testid="voucher-error" />

        <section v-if="editable" class="ppage__section" data-testid="voucher-draft-edit">
          <h2 class="ppage__section-title">修改草稿</h2>
          <form class="ppage__form" novalidate @submit.prevent="saveDraft">
            <p v-if="draftFixedDate" class="ppage__meta" data-testid="draft-fixed-date">傳票日期：{{ draftFixedDate }}（決算調整期固定是年度最後一天）</p>
            <label v-else class="field">
              <span class="field__label">日期 *</span>
              <input v-model="draftDate" type="date" data-testid="draft-date" />
            </label>
            <label v-if="draftPeriodOptions.length > 1 || draftPeriod" class="field">
              <span class="field__label">期別</span>
              <select v-model="draftPeriod" data-testid="draft-period">
                <option v-for="o in draftPeriodOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
              </select>
            </label>
            <label class="field">
              <span class="field__label">摘要 *</span>
              <input v-model="draftSummary" type="text" maxlength="200" data-testid="draft-summary" />
            </label>
            <VoucherEditor v-model="draftLines" testid="draft-lines" />
            <div class="ppage__actions">
              <button type="submit" class="btn" :disabled="store.busy" data-testid="draft-save">儲存草稿</button>
            </div>
          </form>
        </section>

        <div v-if="actions.length" class="ppage__actions acc-v__actions">
          <template v-for="a in actions" :key="a.verb">
            <RouterLink v-if="a.to" :to="a.to" class="btn" :data-testid="`voucher-action-${a.verb}`">{{ a.label }}</RouterLink>
            <button
              v-else
              type="button"
              class="btn"
              :class="{ 'btn--primary': a === v.next_action }"
              :disabled="store.busy"
              :data-testid="`voucher-action-${a.verb}`"
              @click="onAction(a)"
            >
              {{ a.label }}
            </button>
          </template>
        </div>

        <section v-if="panel?.kind === 'reason'" class="ppage__section" data-testid="voucher-reason">
          <h2 class="ppage__section-title">{{ panel.action.label }}</h2>
          <p v-if="panel.action.hint" class="ppage__lead" data-testid="voucher-reason-hint">{{ panel.action.hint }}</p>
          <label class="field">
            <span class="field__label">原因 *</span>
            <textarea v-model="reason" data-testid="voucher-reason-input" />
          </label>
          <label v-if="panel.action.verb === 'reverse' && !panel.action.fixed_date" class="field">
            <span class="field__label">沖回日期</span>
            <input v-model="reverseDate" type="date" data-testid="voucher-reason-date" />
          </label>
          <p v-else-if="panel.action.verb === 'reverse'" class="ppage__meta" data-testid="voucher-reason-fixed-date">沖回日期：{{ panel.action.fixed_date }}</p>
          <PlainError :error="panelError" testid="voucher-reason-error" />
          <div class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="voucher-reason-submit" @click="submitReason">確定{{ panel.action.label }}</button>
            <button type="button" class="btn btn--ghost" @click="panel = null">取消</button>
          </div>
        </section>

        <section v-if="panel?.kind === 'adjust'" class="ppage__section" data-testid="voucher-adjust">
          <h2 class="ppage__section-title">{{ panel.action.label }}</h2>
          <p v-if="panel.action.hint" class="ppage__lead" data-testid="adjust-hint">{{ panel.action.hint }}</p>
          <p v-if="isAuto" class="ppage__lead" data-testid="adjust-locked">
            這張傳票是單據自動產生的。金額錯誤請到原單據作廢或開反向單據：
            <RouterLink v-if="sourcePath" :to="sourcePath">{{ v.source_link?.doc_no || v.source_doc_no }}</RouterLink>
            <span v-else>{{ v.source_doc_no }}</span>
          </p>
          <label class="field">
            <span class="field__label">調整原因 *</span>
            <textarea v-model="reason" data-testid="adjust-reason" />
          </label>
          <VoucherEditor v-model="adjustLines" :lock-amounts="isAuto" testid="adjust-lines" />
          <PlainError :error="panelError" testid="adjust-error" />
          <div class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="adjust-submit" @click="submitAdjust">送出調整</button>
            <button type="button" class="btn btn--ghost" @click="panel = null">取消</button>
          </div>
        </section>
      </template>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-v__summary {
  margin: 0;
  font-size: 1.15rem;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.acc-v__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 10px;
}
.acc-v__no {
  font-size: 1.05rem;
}
.acc-v__people {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 8px;
  margin: 0;
}
.acc-v__people dt {
  font-size: 0.8rem;
  color: var(--ink-faint);
}
.acc-v__people dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.acc-v__links {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
  font-size: 0.9rem;
}
.acc-v__period {
  max-width: 320px;
}
.acc-switch {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.acc-v__table-wrap {
  overflow-x: auto;
}
.acc-v__table {
  width: 100%;
  border-collapse: collapse;
}
.acc-v__table th,
.acc-v__table td {
  padding: 6px 8px;
  border-bottom: 1px solid var(--line);
  text-align: left;
  vertical-align: top;
}
.acc-v__table .num {
  text-align: right;
  white-space: nowrap;
}
.acc-v__acc {
  display: block;
}
.acc-v__why {
  display: block;
  font-size: 0.82rem;
  color: var(--ink-dim);
}
.acc-v__actions {
  justify-content: flex-end;
}
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
