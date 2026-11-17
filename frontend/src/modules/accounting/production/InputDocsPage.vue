<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, InputDocItem, InputDocsOut, InputImportOut, InputImportRow, VatPeriodListItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { docPath } from "../../shared/production/routes";
import { asApiError } from "./components/accountingApi";
import AccTableView from "./components/AccTableView.vue";
import { BK_API, fetchInputDocs, fetchInputImport, fetchVatPeriods } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { yuan } from "./components/voucherApi";
import "./money/money.css";

/**
 * 進項發票（`/erp/accounting/input-docs?vat_period=`）：這一期登錄的進項憑證、還沒補供應商發票號碼的進貨單，
 * 以及大平台進項發票檔的核對結果（系統沒有的、金額不同的、平台查不到的；分段名稱與說明來自後端）。
 * 每一列的按鈕只照後端的 `actions`：帶 `to` 的是站內連結（例如「記為費用」開後端組好、帶 `import_row_id` 的費用單）；
 * `link_receipt` 連到後端找好的進貨單；`reject`「不是我們的」要填原因；其他動詞不顯示。
 * 可以勾「金額含稅」的憑證（後端給 `tax_included_label`，格式 22）列在表格下面，有 `update` 動作時可以改。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();

const periods = shallowRef<VatPeriodListItem[]>([]);
const periodsError = ref<ApiError | null>(null);
const periodsLoaded = ref(false);
const queryPeriod = computed(() => (typeof route.query.vat_period === "string" ? route.query.vat_period : ""));
const period = computed(() => queryPeriod.value || periods.value[0]?.period || "");

const docs = shallowRef<InputDocsOut | null>(null);
const docsError = ref<ApiError | null>(null);
const checks = shallowRef<InputImportOut | null>(null);
const checksError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
let seq = 0;

async function load(): Promise<void> {
  const p = period.value;
  if (!p) return;
  const mine = ++seq;
  docsError.value = null;
  checksError.value = null;
  const [d, c] = await Promise.allSettled([fetchInputDocs(p), fetchInputImport(p)]);
  if (mine !== seq) return;
  if (d.status === "fulfilled") docs.value = d.value;
  else {
    docs.value = null;
    docsError.value = asApiError(d.reason, "讀不到這一期的進項憑證，請稍後再試。");
  }
  if (c.status === "fulfilled") checks.value = c.value;
  else {
    checks.value = null;
    checksError.value = asApiError(c.reason, "讀不到大平台進項發票的核對結果，請稍後再試。");
  }
}

function choosePeriod(e: Event): void {
  const v = (e.target as HTMLSelectElement).value;
  void router.replace({ query: { ...route.query, vat_period: v } });
}

/* ── 每一列的處理 ─────────────────────────── */
const KNOWN = new Set(["link_receipt", "reject"]);
const rowActions = (r: InputImportRow): AccAction[] => (r.actions ?? []).filter((a) => a.to || KNOWN.has(a.verb));
const panel = reactive<{ rowId: string; verb: string; reason: string; receiptId: string }>({ rowId: "", verb: "", reason: "", receiptId: "" });
const panelError = ref<ApiError | null>(null);

function closePanel(): void {
  Object.assign(panel, { rowId: "", verb: "", reason: "", receiptId: "" });
  panelError.value = null;
}

function press(r: InputImportRow, a: AccAction): void {
  error.value = null;
  notice.value = "";
  closePanel();
  panel.rowId = r.id;
  panel.verb = a.verb;
  if (a.verb === "link_receipt" && r.receipt_candidates?.length === 1) panel.receiptId = r.receipt_candidates[0].id;
}

async function submitPanel(r: InputImportRow, a: AccAction): Promise<void> {
  if (store.busy) return;
  panelError.value = null;
  let body: Record<string, unknown>;
  if (a.verb === "reject") {
    const text = panel.reason.trim();
    if (!text) {
      panelError.value = asApiError(null, "請填寫為什麼這張不是我們的發票。");
      return;
    }
    body = { reason: text };
  } else {
    if (!panel.receiptId) {
      panelError.value = asApiError(null, "請選擇要連到哪一張進貨單。");
      return;
    }
    body = { receipt_id: panel.receiptId };
  }
  const res = await store.run("POST", BK_API.inputImportRow(r.id, a.verb), body, { localError: true });
  if (res === null) {
    panelError.value = asApiError(store.lastError, store.error || "沒有處理成功，請再試一次。");
    return;
  }
  closePanel();
  notice.value = `${a.label}：已處理。`;
  await load();
}

const panelAction = (r: InputImportRow): AccAction | null => (panel.rowId === r.id ? (r.actions.find((a) => a.verb === panel.verb) ?? null) : null);
const receiptPath = (id: string) => docPath("pur_receipt", id) ?? "";
const importAction = computed(() => (docs.value?.create_actions ?? []).find((a) => a.verb === "import" && a.to) ?? null);

/* ── 金額含稅（Ruling T19-m4）─────────────────── */
const taxIncludedDocs = computed(() => (docs.value?.items ?? []).filter((i) => i.tax_included_label && i.status === "active"));
const canUpdate = (i: InputDocItem) => (i.actions ?? []).some((a) => a.verb === "update");
async function setTaxIncluded(i: InputDocItem, value: boolean): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("PATCH", BK_API.inputDoc(i.id), { amount_includes_tax: value }, { localError: true, recordVersion: i.row_version });
  if (res === null) error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
  else notice.value = `${i.cells.doc_no ?? ""}：已儲存。`;
  await load();
}

watch(
  period,
  () => {
    closePanel();
    notice.value = "";
    void load();
  },
  { immediate: true },
);
onMounted(async () => {
  try {
    periods.value = await fetchVatPeriods();
  } catch (err) {
    periodsError.value = asApiError(err, "讀不到營業稅期，請稍後再試。");
  } finally {
    periodsLoaded.value = true;
  }
});
</script>

<template>
  <div class="ppage" data-testid="page-input-docs">
    <PageHead code="IN" title="進項發票" lead="這一期可以扣抵的進項發票；匯入財政部平台的進項發票檔後，對不上的會列在下面，一筆一筆決定怎麼處理。">
      <RouterLink v-if="importAction" :to="importAction.to!" class="btn btn--primary" data-testid="input-import-link">{{ importAction.label }}</RouterLink>
      <RouterLink :to="period ? `/erp/accounting/vat/${period}` : '/erp/accounting/vat'" class="btn btn--ghost">營業稅</RouterLink>
    </PageHead>
    <PlainError :error="periodsError" testid="input-periods-error" />
    <LoadingNote v-if="!period && !periodsLoaded" testid="input-periods-loading" />
    <p v-if="!period && periodsLoaded && !periodsError" class="ppage__empty" data-testid="input-no-periods">還沒有營業稅期。</p>
    <label v-if="periods.length" class="field input-period">
      <span class="field__label">營業稅期</span>
      <select :value="period" data-testid="input-period" @change="choosePeriod">
        <option v-for="p in periods" :key="p.period" :value="p.period">{{ p.period_label }}</option>
      </select>
    </label>
    <p v-if="notice" class="ppage__ok" role="status" data-testid="input-ok">{{ notice }}</p>
    <PlainError :error="error" testid="input-error" />

    <section class="ppage__section">
      <h2 class="ppage__section-title">大平台進項發票核對</h2>
      <PlainError :error="checksError" testid="input-checks-error" />
      <LoadingNote v-if="period && !checks && !checksError" testid="input-checks-loading" />
      <template v-if="checks">
        <p v-if="!checks.sections.some((s) => s.rows.length)" class="ppage__empty">沒有要處理的發票。</p>
        <div v-for="s in checks.sections" v-show="s.rows.length" :key="s.key" class="input-section" :data-testid="`input-section-${s.key}`">
          <h3 class="input-section__title">{{ s.label }}（{{ s.rows.length }}）</h3>
          <p v-if="s.explanation" class="ppage__meta">{{ s.explanation }}</p>
          <ul class="ppage__list">
            <li v-for="r in s.rows" :key="r.id" class="ppage__row input-row" :data-testid="`input-row-${r.id}`">
              <div class="ppage__main">
                <span class="ppage__name">{{ r.invoice_no }} · {{ r.seller_name || r.seller_tax_id }}</span>
                <span class="ppage__meta">
                  {{ r.invoice_date }} · 未稅 <span class="num">{{ yuan(r.net) }}</span> 元 · 稅額 <span class="num">{{ yuan(r.tax) }}</span> 元 · {{ r.status_label }}
                </span>
                <span v-if="r.explanation" class="ppage__meta">{{ r.explanation }}</span>
                <span v-for="a in rowActions(r).filter((x) => x.to && x.hint)" :key="`hint-${a.verb}`" class="ppage__meta" :data-testid="`input-action-hint-${a.verb}-${r.id}`">{{ a.hint }}</span>
              </div>
              <div class="ppage__actions">
                <template v-for="a in rowActions(r)" :key="a.verb">
                  <RouterLink v-if="a.to" :to="a.to" class="btn btn--sm" :data-testid="`input-action-${a.verb}-${r.id}`">{{ a.label }}</RouterLink>
                  <button v-else type="button" class="btn btn--sm" :data-testid="`input-action-${a.verb}-${r.id}`" @click="press(r, a)">{{ a.label }}</button>
                </template>
              </div>
              <form v-if="panelAction(r)" class="input-panel" novalidate :data-testid="`input-panel-${r.id}`" @submit.prevent="submitPanel(r, panelAction(r)!)">
                <p v-if="panelAction(r)!.hint" class="ppage__meta">{{ panelAction(r)!.hint }}</p>
                <label v-if="panel.verb === 'reject'" class="field">
                  <span class="field__label">為什麼不是我們的（必填）</span>
                  <textarea v-model="panel.reason" rows="2" maxlength="500" data-testid="input-reject-reason" />
                </label>
                <label v-else class="field">
                  <span class="field__label">連到哪一張進貨單</span>
                  <select v-model="panel.receiptId" data-testid="input-receipt">
                    <option value="">請選擇</option>
                    <option v-for="c in r.receipt_candidates ?? []" :key="c.id" :value="c.id">{{ c.label }}</option>
                  </select>
                </label>
                <PlainError :error="panelError" testid="input-panel-error" />
                <div class="ppage__actions">
                  <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="input-panel-submit">{{ panelAction(r)!.label }}</button>
                  <button type="button" class="btn btn--ghost btn--sm" @click="closePanel">取消</button>
                </div>
              </form>
            </li>
          </ul>
        </div>
      </template>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">這一期的進項憑證</h2>
      <PlainError :error="docsError" testid="input-docs-error" />
      <LoadingNote v-if="period && !docs && !docsError" testid="input-docs-loading" />
      <template v-if="docs">
        <div v-if="docs.missing_receipts.length" class="money-note" data-testid="input-missing">
          <p class="input-missing__lead">這些進貨單已經入帳，但還沒有補上供應商發票號碼：</p>
          <p v-if="docs.missing_receipts_explanation" class="input-missing__lead" data-testid="input-missing-explanation">{{ docs.missing_receipts_explanation }}</p>
          <ul class="input-missing__list">
            <li v-for="m in docs.missing_receipts" :key="m.receipt_id">
              <RouterLink v-if="receiptPath(m.receipt_id)" :to="receiptPath(m.receipt_id)">{{ m.doc_no }}</RouterLink>
              <span v-else>{{ m.doc_no }}</span>
              <template v-if="m.supplier_name"> · {{ m.supplier_name }}</template> · <span class="num">{{ yuan(m.total) }}</span> 元
              <span v-if="m.reason" class="ppage__meta" :data-testid="`input-missing-reason-${m.receipt_id}`"> · {{ m.reason }}</span>
            </li>
          </ul>
        </div>
        <p v-if="!docs.items.length" class="ppage__empty">這一期還沒有進項憑證。</p>
        <AccTableView v-else :table="{ columns: docs.columns, rows: docs.items.map((i) => ({ key: i.id, cells: i.cells })) }" testid="input-docs" />
        <ul v-if="taxIncludedDocs.length" class="ppage__list" data-testid="input-tax-included">
          <li v-for="i in taxIncludedDocs" :key="i.id" class="ppage__row">
            <label class="ppage__check">
              <input
                type="checkbox"
                :checked="i.amount_includes_tax === true"
                :disabled="!canUpdate(i) || store.busy"
                :data-testid="`input-tax-included-${i.id}`"
                @change="setTaxIncluded(i, ($event.target as HTMLInputElement).checked)"
              />
              {{ i.cells.doc_no }}：{{ i.tax_included_label }}
            </label>
          </li>
        </ul>
      </template>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.input-period {
  max-width: 320px;
}
.input-section {
  display: grid;
  gap: 6px;
}
.input-section__title {
  margin: 0;
  font-size: 1rem;
}
.input-row {
  flex-wrap: wrap;
}
.input-panel {
  flex-basis: 100%;
  display: grid;
  gap: 8px;
  max-width: 640px;
}
.input-missing__lead {
  margin: 0 0 4px;
}
.input-missing__list {
  margin: 0;
  padding-left: 1.2em;
}
</style>
