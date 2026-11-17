<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccYearItem, AccYearOut, WorkflowStep } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import AccTableView from "./components/AccTableView.vue";
import { actionOf, BK_API, fetchYear, fetchYears, retentionText } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import WorkflowCard from "./components/WorkflowCard.vue";

/**
 * 年結（`/erp/accounting/year-close/:fy?`）：沒有年度時列出各年度；有年度時是四步的工作流程卡片
 * （月份都結帳、決算調整都過帳、預覽結帳傳票、確認）。步驟、預覽表格與按鈕（年結、重新開啟年度、重新產生封存包）
 * 全部來自後端；後端說可以了（`ready`）且沒有擋住的步驟才能按年結。年結後顯示封存包下載與保存年限；封存包檔案
 * 不見或與紀錄不符時後端改給「重新產生封存包」。
 */
const route = useRoute();
const store = useWorkspaceStore();

const fy = computed(() => (typeof route.params.fy === "string" ? route.params.fy : ""));

const years = shallowRef<AccYearItem[]>([]);
const yearsLoaded = ref(false);
const yearsError = ref<ApiError | null>(null);
const data = shallowRef<AccYearOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
let seq = 0;

async function loadYears(): Promise<void> {
  yearsError.value = null;
  try {
    years.value = await fetchYears();
  } catch (err) {
    yearsError.value = asApiError(err, "讀不到會計年度，請稍後再試。");
  } finally {
    yearsLoaded.value = true;
  }
}

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const res = await fetchYear(fy.value);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      loadError.value = asApiError(err, "讀不到這個年度的年結狀態，請稍後再試。");
    }
  }
}

const steps = computed<WorkflowStep[]>(() => data.value?.steps ?? []);
const closeAction = computed(() => actionOf(data.value?.actions, "close"));
const reopenAction = computed(() => actionOf(data.value?.actions, "reopen"));
const rebuildAction = computed(() => actionOf(data.value?.actions, "rebuild_archive"));
const canClose = computed(() => data.value?.ready === true && !steps.value.some((s) => s.status === "blocked"));

async function close(): Promise<void> {
  if (!closeAction.value || !canClose.value || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", BK_API.yearAction(fy.value, "close"), {}, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有年結成功，請再試一次。");
    await load();
    return;
  }
  notice.value = "這個年度已經年結，年度封存包也產生好了。";
  await load();
}

async function rebuild(): Promise<void> {
  if (!rebuildAction.value || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", BK_API.yearAction(fy.value, "rebuild_archive"), {}, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有重新產生封存包，請再試一次。");
    return;
  }
  notice.value = "年度封存包已經重新產生。";
  await load();
}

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
  const res = await store.run("POST", BK_API.yearAction(fy.value, "reopen"), { reason: reason.value.trim() }, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有重新開啟，請再試一次。");
    return;
  }
  reopening.value = false;
  reason.value = "";
  notice.value = "這個年度已經重新開啟。";
  await load();
}

const downloadError = ref("");
async function downloadArchive(y: AccYearItem): Promise<void> {
  downloadError.value = (await downloadFile(BK_API.yearArchive(y.fiscal_year), y.archive_file_name)) ?? "";
}

watch(
  fy,
  (v) => {
    data.value = null;
    error.value = null;
    notice.value = "";
    reopening.value = false;
    reason.value = "";
    downloadError.value = "";
    if (v) void load();
    else void loadYears();
  },
  { immediate: true },
);

const yearPath = (y: number) => `/erp/accounting/year-close/${y}`;
</script>

<template>
  <div class="ppage" data-testid="page-year-close">
    <PageHead code="YEAR" title="年結" lead="會計年度最後一個月結帳後，可以在決算調整期補記調整，再跟著步驟年結；年結會產生結帳傳票與年度封存包。">
      <RouterLink v-if="fy" to="/erp/accounting/year-close" class="btn">所有年度</RouterLink>
      <RouterLink to="/erp/accounting/archives" class="btn btn--ghost">年度封存</RouterLink>
    </PageHead>

    <section v-if="!fy" class="ppage__section">
      <PlainError :error="yearsError" testid="year-list-error" />
      <LoadingNote v-if="!yearsLoaded" testid="year-list-loading" />
      <p v-if="yearsLoaded && !yearsError && !years.length" class="ppage__empty">還沒有會計年度。</p>
      <ul class="ppage__list" data-testid="years">
        <li v-for="y in years" :key="y.fiscal_year" class="ppage__row">
          <div class="ppage__main">
            <RouterLink :to="yearPath(y.fiscal_year)" class="ppage__name" :data-testid="`year-${y.fiscal_year}`">{{ y.fiscal_year_label }}</RouterLink>
            <span class="ppage__meta">{{ y.status_label }}</span>
          </div>
        </li>
      </ul>
    </section>

    <template v-else>
      <PlainError :error="loadError" testid="year-load-error" />
      <LoadingNote v-if="!data && !loadError" testid="year-loading" />
      <template v-if="data">
        <section class="ppage__section">
          <p class="year-head">
            <strong data-testid="year-label">{{ data.fiscal_year_label }}</strong>
            <span class="year-status" data-testid="year-status">{{ data.status_label }}</span>
          </p>
          <p v-if="notice" class="ppage__ok" role="status" data-testid="year-ok">{{ notice }}</p>
          <PlainError :error="error" testid="year-error" />
          <div v-if="data.archive_ready" class="year-archive" data-testid="year-archive">
            <button type="button" class="btn btn--primary" data-testid="year-archive-download" @click="downloadArchive(data)">下載年度封存包</button>
            <span class="ppage__meta" data-testid="year-retention">{{ retentionText(data.retention) }}</span>
          </div>
          <p v-if="downloadError" class="ppage__error" role="alert" data-testid="year-download-error">{{ downloadError }}</p>
          <div class="ppage__actions">
            <button v-if="closeAction" type="button" class="btn btn--primary" :disabled="!canClose || store.busy" data-testid="year-close" @click="close">{{ closeAction.label }}</button>
            <button v-if="reopenAction && !reopening" type="button" class="btn" data-testid="year-reopen" @click="reopening = true">{{ reopenAction.label }}</button>
            <button v-if="rebuildAction" type="button" class="btn" :disabled="store.busy" data-testid="year-rebuild-archive" @click="rebuild">{{ rebuildAction.label }}</button>
          </div>
          <p v-if="rebuildAction?.hint" class="ppage__meta" data-testid="year-rebuild-hint">{{ rebuildAction.hint }}</p>
          <p v-if="closeAction?.hint" class="ppage__meta" data-testid="year-close-hint">{{ closeAction.hint }}</p>
          <form v-if="reopening && reopenAction" class="year-form" novalidate data-testid="year-reopen-panel" @submit.prevent="reopen">
            <p v-if="reopenAction.hint" class="ppage__meta">{{ reopenAction.hint }}</p>
            <label class="field">
              <span class="field__label">為什麼要重新開啟（必填）</span>
              <textarea v-model="reason" rows="2" maxlength="150" data-testid="year-reopen-reason" />
            </label>
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="year-reopen-submit">{{ reopenAction.label }}</button>
              <button type="button" class="btn btn--ghost" @click="reopening = false">取消</button>
            </div>
          </form>
        </section>
        <WorkflowCard :title="`${data.fiscal_year_label}年結`" :steps="steps" testid="year-steps">
          <template #step="{ step }">
            <template v-if="step.key === 'preview'">
              <AccTableView v-if="data.preview.rows.length" :table="data.preview" testid="year-preview" />
              <p v-else class="ppage__meta" data-testid="year-preview-empty">沒有要結轉的損益。</p>
            </template>
          </template>
        </WorkflowCard>
      </template>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.year-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 12px;
  margin: 0;
}
.year-status {
  font-size: 0.85rem;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 0 8px;
}
.year-archive {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}
.year-form {
  display: grid;
  gap: 8px;
  max-width: 640px;
}
</style>
