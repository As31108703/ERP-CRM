<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { ApiError } from "../../../api/client";
import type { AccAction, MonthCloseOut, WorkflowStep } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import { fetchMonth, LEDGER_API, taipeiDate } from "./components/ledgerApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import WorkflowCard from "./components/WorkflowCard.vue";

/**
 * 一個月份的月結（`/erp/accounting/closing/:yyyymm`）：步驟、狀態、為什麼要做、原因與「去處理」都由後端算好。
 * 業務草稿這類提醒要勾選「日後處理」（送 `period.ack`；能不能勾看後端的 `ack.allowed`）；
 * 後端說都通過了（`ready`）且沒有擋住的步驟才能按「結帳」。
 * 結帳、重新開啟兩個按鈕只照後端的 `actions`（依狀態與權限給）。
 * 重新開啟要填原因；後端回 409 `vat_filed_ack_required` 時把後端的提示當成勾選項，勾了再送一次。
 */
const route = useRoute();
const store = useWorkspaceStore();

const period = computed(() => String(route.params.yyyymm ?? ""));
const data = shallowRef<MonthCloseOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const res = await fetchMonth(period.value);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      loadError.value = asApiError(err, "讀不到這個月的月結狀態，請稍後再試。");
    }
  }
}

const steps = computed<WorkflowStep[]>(() => data.value?.steps ?? []);
const act = (verb: string): AccAction | null => data.value?.actions?.find((a) => a.verb === verb) ?? null;
const lockAction = computed(() => act("lock"));
const reopenAction = computed(() => act("reopen"));
const acksDone = computed(() => steps.value.every((s) => !s.ack || s.ack.acknowledged));
const canLock = computed(() => data.value?.ready === true && acksDone.value && !steps.value.some((s) => s.status === "blocked"));

/* ── 日後處理 ─────────────────────────── */
async function acknowledge(s: WorkflowStep, e: Event): Promise<void> {
  const box = e.target as HTMLInputElement;
  // 勾選框只反映後端的狀態：先還原，後端記下來、重新讀取之後才會打勾
  box.checked = s.ack?.acknowledged === true;
  if (!s.ack || s.ack.acknowledged || !s.ack.allowed || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", LEDGER_API.monthAction(period.value, "ack"), { step: s.key }, { localError: true });
  if (res === null) error.value = asApiError(store.lastError, store.error || "沒有記下來，請再試一次。");
  await load();
}

/* ── 結帳 ─────────────────────────── */
async function lock(): Promise<void> {
  if (!canLock.value || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", LEDGER_API.monthAction(period.value, "lock"), { acknowledge_drafts: acksDone.value }, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有結帳成功，請再試一次。");
    await load();
    return;
  }
  notice.value = "這個月已經結帳。";
  await load();
}

/* ── 重新開啟 ─────────────────────────── */
const reopening = ref(false);
const reason = ref("");
const ackHint = ref("");
const ackChecked = ref(false);
const reopenError = ref<ApiError | null>(null);

function closeReopen(): void {
  reopening.value = false;
  reason.value = "";
  ackHint.value = "";
  ackChecked.value = false;
  reopenError.value = null;
}

async function reopen(): Promise<void> {
  if (store.busy) return;
  reopenError.value = null;
  const text = reason.value.trim();
  if (!text) {
    reopenError.value = asApiError(null, "請填寫重新開啟的原因。");
    return;
  }
  if (ackHint.value && !ackChecked.value) return;
  const res = await store.run("POST", LEDGER_API.monthAction(period.value, "reopen"), { reason: text, acknowledge: ackChecked.value }, { localError: true });
  if (res === null) {
    const e = asApiError(store.lastError, store.error || "沒有重新開啟，請再試一次。");
    if (e instanceof ApiError && e.code === "vat_filed_ack_required") {
      ackHint.value = e.message;
      ackChecked.value = false;
    } else {
      reopenError.value = e;
    }
    return;
  }
  closeReopen();
  notice.value = "這個月已經重新開啟。";
  await load();
}

watch(
  period,
  () => {
    data.value = null;
    error.value = null;
    notice.value = "";
    closeReopen();
    void load();
  },
  { immediate: true },
);

</script>

<template>
  <div class="ppage" data-testid="page-month-close">
    <PageHead code="CLOSE" title="月結" lead="每一步都會說明為什麼要做；沒通過的按「去處理」。">
      <RouterLink to="/erp/accounting/closing" class="btn">所有月份</RouterLink>
    </PageHead>
    <PlainError :error="loadError" testid="close-load-error" />
    <LoadingNote v-if="!data && !loadError" testid="close-loading" />
    <template v-if="data">
      <section class="ppage__section">
        <p class="close-head">
          <strong data-testid="close-period">{{ data.period_label }}</strong>
          <span class="close-status" data-testid="close-status">{{ data.status_label }}</span>
          <span v-if="data.locked_by_label" class="ppage__meta" data-testid="close-locked-by">
            {{ data.locked_by_label }}<template v-if="data.locked_at">，{{ taipeiDate(data.locked_at) }}</template>
          </span>
        </p>
        <p v-if="notice" class="ppage__ok" role="status" data-testid="close-notice">{{ notice }}</p>
        <PlainError :error="error" testid="close-error" />
        <div class="close-actions">
          <button
            v-if="lockAction"
            type="button"
            class="btn btn--primary"
            :disabled="!canLock || store.busy"
            data-testid="close-lock"
            @click="lock"
          >{{ lockAction.label }}</button>
          <button v-if="reopenAction && !reopening" type="button" class="btn" data-testid="close-reopen" @click="reopening = true">{{ reopenAction.label }}</button>
        </div>
        <p v-if="lockAction?.hint" class="ppage__meta" data-testid="close-lock-hint">{{ lockAction.hint }}</p>
        <form v-if="reopening && reopenAction" class="close-reopen" novalidate data-testid="reopen-panel" @submit.prevent="reopen">
          <label class="field">
            <span class="field__label">為什麼要重新開啟（必填）</span>
            <textarea v-model="reason" rows="2" maxlength="500" data-testid="reopen-reason" />
          </label>
          <label v-if="ackHint" class="ppage__check close-ack">
            <input v-model="ackChecked" type="checkbox" data-testid="reopen-ack" />
            <span data-testid="reopen-ack-label">{{ ackHint }}</span>
          </label>
          <PlainError :error="reopenError" testid="reopen-error" />
          <div class="close-actions">
            <button type="submit" class="btn btn--primary" :disabled="store.busy || (!!ackHint && !ackChecked)" data-testid="reopen-submit">{{ reopenAction.label }}</button>
            <button type="button" class="btn btn--ghost" data-testid="reopen-cancel" @click="closeReopen">取消</button>
          </div>
        </form>
      </section>
      <WorkflowCard :title="`${data.period_label}月結`" :steps="steps" testid="close-steps">
        <template #step="{ step }">
          <label v-if="step.ack" class="ppage__check close-ack" :data-testid="`close-ack-label-${step.key}`">
            <input
              type="checkbox"
              :checked="step.ack.acknowledged"
              :disabled="step.ack.acknowledged || !step.ack.allowed || store.busy"
              :data-testid="`close-ack-${step.key}`"
              @change="acknowledge(step, $event)"
            />
            <span><strong>日後處理</strong>：{{ step.ack.label }}</span>
          </label>
        </template>
      </WorkflowCard>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.close-head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px 12px;
  margin: 0;
}
.close-status {
  font-size: 0.85rem;
  border: 1px solid var(--line);
  border-radius: 999px;
  padding: 0 8px;
}
.close-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.close-reopen {
  display: grid;
  gap: 8px;
  max-width: 640px;
}
.close-ack {
  align-items: flex-start;
}
</style>
