<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { VatFile, VatPeriodListItem, VatPeriodOut, WorkflowStep } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWorkspaceStore } from "../../../stores/workspace";
import { warningList, warningText } from "../../shared/production/warnings";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import AccTableView from "./components/AccTableView.vue";
import { actionOf, BK_API, fetchVatPeriod, fetchVatPeriods } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { parseAmount, yuan } from "./components/voucherApi";
import WorkflowCard from "./components/WorkflowCard.vue";
import "./money/money.css";

/**
 * 營業稅（401）：`/erp/accounting/vat` 列出各期，`/erp/accounting/vat/:period` 是一期的七個步驟。
 * 步驟、狀態、說明、各步的數字表格、提醒（`notices`，依 `step` 放進那一步）、帳與發票的差異說明、
 * 四個下載檔與按鈕（準備完成、標記已申報、重新開啟）全部來自後端；前端不算稅、不寫規則。
 * 差異的 `needs_review` 為 true 時標「請確認」。標記已申報要填申報日，收執編號選填。
 */
const route = useRoute();
const store = useWorkspaceStore();
/**
 * 銷項那一步連到這一期的發票清單（SP4 Task 14；公司有電子發票模組、看得到發票時才有）。帶 `vat_period`
 * （營業稅期，後端依公司的申報週期解讀，按月申報的單數月也可以），不是發票的雙月期別。
 */
const invoicesLink = computed(() => {
  const view = store.companyView;
  if (!view?.modules.includes("einvoice") || !view.permissions.includes("einvoice:read") || !period.value) return null;
  return `/erp/einvoice/invoices?vat_period=${encodeURIComponent(period.value)}`;
});

const period = computed(() => (typeof route.params.period === "string" ? route.params.period : ""));

/* ── 清單 ─────────────────────────── */
const periods = shallowRef<VatPeriodListItem[]>([]);
const listLoaded = ref(false);
const listError = ref<ApiError | null>(null);

async function loadList(): Promise<void> {
  listError.value = null;
  try {
    periods.value = await fetchVatPeriods();
  } catch (err) {
    listError.value = asApiError(err, "讀不到營業稅期，請稍後再試。");
  } finally {
    listLoaded.value = true;
  }
}

/* ── 一期 ─────────────────────────── */
const data = shallowRef<VatPeriodOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const res = await fetchVatPeriod(period.value);
    if (mine === seq) {
      data.value = res;
      // 第一期的上期累積留抵從後端已存的值開始，重新準備時不會變回 0
      if (res.needs_carry_forward_in && carryIn.value === "" && res.carry_forward_in != null) carryIn.value = String(res.carry_forward_in);
    }
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      loadError.value = asApiError(err, "讀不到這一期的營業稅資料，請稍後再試。");
    }
  }
}

const steps = computed<WorkflowStep[]>(() => data.value?.steps ?? []);
const stepKeys = computed(() => new Set(steps.value.map((s) => s.key)));
const noticesOf = (key: string): string[] => (data.value?.notices ?? []).filter((n) => n.step === key).map((n) => n.text);
/** 對不到任何步驟的提醒放在最上面。 */
const looseNotices = computed(() => (data.value?.notices ?? []).filter((n) => !stepKeys.value.has(n.step)).map((n) => n.text));
const prepareAction = computed(() => actionOf(data.value?.actions, "prepare"));
const filedAction = computed(() => actionOf(data.value?.actions, "mark_filed"));
const reopenAction = computed(() => actionOf(data.value?.actions, "reopen"));

function failed(fallback: string): void {
  error.value = asApiError(store.lastError, store.error || fallback);
}

/* ── 準備完成 ─────────────────────────── */
const carryIn = ref("");
async function prepare(): Promise<void> {
  if (!prepareAction.value || store.busy) return;
  error.value = null;
  notice.value = "";
  const body: Record<string, unknown> = {};
  if (data.value?.needs_carry_forward_in) {
    const n = parseAmount(carryIn.value || "0");
    if (n === null || n < 0) {
      error.value = asApiError(null, "上期累積留抵稅額請填整數元（沒有就填 0）。");
      return;
    }
    body.carry_forward_in = n;
  }
  const res = await store.run("POST", BK_API.vatAction(period.value, "prepare"), body, { localError: true });
  if (res === null) return failed("沒有完成，請再試一次。");
  notice.value = "這一期已經準備完成。";
  await load();
}

/* ── 標記已申報 ─────────────────────────── */
const filedOn = ref("");
const filingRef = ref("");
const fileError = ref<ApiError | null>(null);
/** 標記申報的回應提醒（例如 `vat_filing_uncertain`：申報後才確認的發票或折讓），照登 `label`。 */
const filingWarnings = ref<string[]>([]);
async function markFiled(): Promise<void> {
  if (!filedAction.value || store.busy) return;
  fileError.value = null;
  notice.value = "";
  filingWarnings.value = [];
  if (!filedOn.value) {
    fileError.value = asApiError(null, "請填申報日。");
    return;
  }
  const body: Record<string, unknown> = { filed_on: filedOn.value };
  if (filingRef.value.trim()) body.filing_ref = filingRef.value.trim();
  const res = await store.run("POST", BK_API.vatAction(period.value, "mark_filed"), body, { localError: true });
  if (res === null) {
    fileError.value = asApiError(store.lastError, store.error || "沒有標記成功，請再試一次。");
    return;
  }
  notice.value = "已標記為已申報。";
  filingWarnings.value = warningList((res as { warnings?: unknown }).warnings).map(warningText);
  await load();
}

/* ── 重新開啟 ─────────────────────────── */
const reopening = ref(false);
const reason = ref("");
async function reopen(): Promise<void> {
  if (!reopenAction.value || store.busy) return;
  error.value = null;
  notice.value = "";
  if (!reason.value.trim()) {
    error.value = asApiError(null, "請填寫重新開啟的原因。");
    return;
  }
  const res = await store.run("POST", BK_API.vatAction(period.value, "reopen"), { reason: reason.value.trim() }, { localError: true });
  if (res === null) return failed("沒有重新開啟，請再試一次。");
  reopening.value = false;
  reason.value = "";
  notice.value = "這一期已經重新開啟。";
  await load();
}

/* ── 下載 ─────────────────────────── */
const downloadError = ref("");
async function download(f: VatFile): Promise<void> {
  downloadError.value = (await downloadFile(f.url, f.file_name)) ?? "";
}

watch(
  period,
  (p) => {
    data.value = null;
    error.value = null;
    fileError.value = null;
    notice.value = "";
    reopening.value = false;
    reason.value = "";
    carryIn.value = "";
    filedOn.value = "";
    filingRef.value = "";
    if (p) void load();
    else void loadList();
  },
  { immediate: true },
);

const vatPath = (p: string) => `/erp/accounting/vat/${encodeURIComponent(p)}`;
</script>

<template>
  <div class="ppage" data-testid="page-vat">
    <PageHead code="VAT" title="營業稅（401）" lead="跟著步驟走：核對銷項與進項、看懂帳與發票的差異、下載申報檔，申報後回來標記已申報。">
      <RouterLink v-if="period" to="/erp/accounting/vat" class="btn">所有期別</RouterLink>
      <RouterLink to="/erp/accounting/input-docs" class="btn btn--ghost">進項發票</RouterLink>
    </PageHead>

    <!-- 清單 -->
    <section v-if="!period" class="ppage__section">
      <PlainError :error="listError" testid="vat-list-error" />
      <LoadingNote v-if="!listLoaded" testid="vat-list-loading" />
      <p v-if="listLoaded && !listError && !periods.length" class="ppage__empty">還沒有營業稅期。</p>
      <ul class="ppage__list" data-testid="vat-periods">
        <li v-for="p in periods" :key="p.period" class="ppage__row">
          <div class="ppage__main">
            <RouterLink :to="vatPath(p.period)" class="ppage__name" :data-testid="`vat-period-${p.period}`">{{ p.period_label }}</RouterLink>
            <span class="ppage__meta">{{ p.status_label }} · 截止日 {{ p.due_date }}</span>
          </div>
        </li>
      </ul>
    </section>

    <!-- 一期 -->
    <template v-else>
      <PlainError :error="loadError" testid="vat-load-error" />
      <LoadingNote v-if="!data && !loadError" testid="vat-loading" />
      <template v-if="data">
        <section class="ppage__section">
          <p class="vat-head">
            <strong data-testid="vat-period">{{ data.period_label }}</strong>
            <span class="vat-status" data-testid="vat-status">{{ data.status_label }}</span>
            <span class="ppage__meta" data-testid="vat-due">截止日 {{ data.due_date }}<template v-if="data.days_left >= 0">（還有 {{ data.days_left }} 天）</template></span>
          </p>
          <p v-for="n in looseNotices" :key="n" class="money-note" data-testid="vat-notice">{{ n }}</p>
          <p v-if="notice" class="ppage__ok" role="status" data-testid="vat-ok">{{ notice }}</p>
          <p v-for="w in filingWarnings" :key="w" class="money-note" role="status" data-testid="vat-filing-warning">{{ w }}</p>
          <PlainError :error="error" testid="vat-error" />
          <form v-if="prepareAction" class="ppage__inline" novalidate data-testid="vat-prepare-form" @submit.prevent="prepare">
            <label v-if="data.needs_carry_forward_in" class="field">
              <span class="field__label">上期累積留抵稅額（第一期請填，沒有就填 0）</span>
              <input v-model="carryIn" inputmode="numeric" data-testid="vat-carry-in" />
            </label>
            <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="vat-prepare">{{ prepareAction.label }}</button>
          </form>
          <p v-if="prepareAction?.hint" class="ppage__meta">{{ prepareAction.hint }}</p>
          <div v-if="reopenAction" class="ppage__actions">
            <button v-if="!reopening" type="button" class="btn" data-testid="vat-reopen" @click="reopening = true">{{ reopenAction.label }}</button>
          </div>
          <form v-if="reopening && reopenAction" class="vat-form" novalidate data-testid="vat-reopen-panel" @submit.prevent="reopen">
            <p v-if="reopenAction.hint" class="ppage__meta">{{ reopenAction.hint }}</p>
            <label class="field">
              <span class="field__label">為什麼要重新開啟（必填）</span>
              <textarea v-model="reason" rows="2" maxlength="500" data-testid="vat-reopen-reason" />
            </label>
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="vat-reopen-submit">{{ reopenAction.label }}</button>
              <button type="button" class="btn btn--ghost" @click="reopening = false">取消</button>
            </div>
          </form>
        </section>

        <WorkflowCard :title="`${data.period_label}營業稅`" :steps="steps" testid="vat-steps">
          <template #step="{ step }">
            <p v-for="n in noticesOf(step.key)" :key="n" class="money-note" :data-testid="`vat-notice-${step.key}`">{{ n }}</p>
            <AccTableView v-if="data.tables?.[step.key]" :table="data.tables[step.key]" :testid="`vat-table-${step.key}`" />
            <p v-if="step.key === 'output' && invoicesLink"><RouterLink :to="invoicesLink" class="btn btn--sm" data-testid="vat-invoices-link">看這一期開出的發票</RouterLink></p>

            <ul v-if="step.key === 'differences' && data.differences.length" class="ppage__list" data-testid="vat-differences">
              <li v-for="(d, i) in data.differences" :key="i" class="ppage__row" data-testid="vat-difference">
                <div class="ppage__main">
                  <span class="ppage__name">
                    {{ d.kind_label }} <span class="num">{{ yuan(d.amount) }}</span> 元
                    <span v-if="d.needs_review" class="badge badge--warn" data-testid="vat-difference-review">請確認</span>
                  </span>
                  <span class="ppage__meta" data-testid="vat-difference-explanation">{{ d.explanation }}</span>
                </div>
              </li>
            </ul>

            <div v-if="step.key === 'files' && data.files.length" class="ppage__actions" data-testid="vat-files">
              <button v-for="f in data.files" :key="f.key" type="button" class="btn btn--sm" :data-testid="`vat-file-${f.key}`" @click="download(f)">{{ f.label }}</button>
            </div>
            <p v-if="step.key === 'files' && downloadError" class="ppage__error" role="alert" data-testid="vat-download-error">{{ downloadError }}</p>

            <form v-if="step.key === 'filing' && filedAction" class="vat-form" novalidate data-testid="vat-filed-form" @submit.prevent="markFiled">
              <p v-if="filedAction.hint" class="ppage__meta">{{ filedAction.hint }}</p>
              <div class="ppage__inline">
                <label class="field">
                  <span class="field__label">申報日（必填）</span>
                  <input v-model="filedOn" type="date" data-testid="vat-filed-on" />
                </label>
                <label class="field">
                  <span class="field__label">收執編號（選填）</span>
                  <input v-model="filingRef" maxlength="60" data-testid="vat-filing-ref" />
                </label>
              </div>
              <PlainError :error="fileError" testid="vat-filed-error" />
              <div class="ppage__actions">
                <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="vat-mark-filed">{{ filedAction.label }}</button>
              </div>
            </form>
          </template>
        </WorkflowCard>
      </template>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.vat-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 12px;
  margin: 0;
}
.vat-status {
  font-size: 0.85rem;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 0 8px;
}
.vat-form {
  display: grid;
  gap: 8px;
  max-width: 640px;
}
.badge {
  margin-left: 6px;
}
</style>
