<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { PrivacyLookup, PrivacyOptions, PrivacyRequest } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWriteGuard } from "../../../lib/writeGuard";
import { erpErrorMessage, staleAfter } from "../../shared/production/errors";
import PageHead from "../../shared/PageHead.vue";
import StepProgress from "../../../ui/StepProgress.vue";
import ErasePlan from "./ErasePlan.vue";
import SubjectLookup from "./SubjectLookup.vue";
import { dueText, fetchPrivacyOptions, fetchPrivacyRequests, PRIVACY_API, privacyWrite, SUBJECT_EXPORT_FILENAME, type SubjectKey } from "./privacyApi";

/**
 * 個資請求（`/company/privacy`，`privacy:manage`：老闆與會計）。
 * - 頁面固定顯示後端的說明（「帳務單據依法要保存，…保存期滿自動清除。」）；
 * - 請求清單：種類、收件日、期限與剩餘天數（逾期紅字）、狀態與結果，未結案的可以處理或結案；
 * - 處理一筆請求分三步：「找到這個人 → 選擇要做什麼 → 系統告訴你哪些會刪、哪些依法保留到哪一天」。
 *   動作有「匯出給當事人」「更正（連到原紀錄）」「停止利用並遮蔽」（`ErasePlan`，二次確認）。
 * 查找鍵（email、手機…）與查到的資料只放在這個頁面的區域狀態，送出時用不存 pending 的寫入
 * （`privacyWrite`），不進網址與瀏覽器儲存；換頁就清掉。選項與名稱都由後端給（R-29）。
 * 唯讀期間照常處理（R-30）；平台支援人員檢視時停用。
 */
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const options = shallowRef<PrivacyOptions | null>(null);
const requests = ref<PrivacyRequest[]>([]);
const explain = ref("");
const loadError = ref("");
const error = ref("");
const done = ref("");
const busy = ref(false);
const resultEl = ref<HTMLElement | null>(null);

async function loadRequests(): Promise<void> {
  try {
    const view = await fetchPrivacyRequests();
    requests.value = Array.isArray(view?.items) ? view.items : [];
    explain.value = typeof view?.explain === "string" ? view.explain : "";
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

async function load(): Promise<void> {
  loadError.value = "";
  try {
    options.value = await fetchPrivacyOptions();
    if (!explain.value) explain.value = options.value.explain;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
  await loadRequests();
}
onMounted(load);

async function showResult(): Promise<void> {
  await nextTick();
  resultEl.value?.focus();
}

/** 送出一個個資寫入；成功回傳回應，失敗把訊息放在結果區並視需要重讀清單。 */
async function send(path: string, body: Record<string, unknown>) {
  if (busy.value || guard.disabled.value) return null;
  busy.value = true;
  error.value = "";
  done.value = "";
  try {
    return await privacyWrite(path, body);
  } catch (err) {
    error.value = erpErrorMessage(err);
    if (staleAfter(err)) await loadRequests();
    await showResult();
    return null;
  } finally {
    busy.value = false;
  }
}

// --- 新增請求 -------------------------------------------------------------------------------

function today(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

const creating = ref(false);
const form = reactive({ kind: "", received_on: today(), verification_note: "", key_kind: "", key_value: "" });

function openCreate(): void {
  const o = options.value;
  form.kind = o?.request_kinds[0]?.value ?? "";
  form.key_kind = o?.key_kinds[0]?.value ?? "";
  form.received_on = today();
  form.verification_note = "";
  form.key_value = "";
  creating.value = true;
}

async function create(): Promise<void> {
  const res = await send(PRIVACY_API.requests, { ...form, key_value: form.key_value.trim() });
  if (res === null) return;
  creating.value = false;
  form.key_value = "";
  form.verification_note = "";
  done.value = "已建立個資請求。";
  await loadRequests();
  await showResult();
}

// --- 結案 -----------------------------------------------------------------------------------

const closing = ref<number | null>(null);
const closeForm = reactive({ status: "", result_note: "" });

function openClose(r: PrivacyRequest): void {
  closing.value = r.id;
  closeForm.status = options.value?.close_statuses[0]?.value ?? "";
  closeForm.result_note = r.result_note ?? "";
}

async function close(r: PrivacyRequest): Promise<void> {
  const body: Record<string, unknown> = { status: closeForm.status };
  if (closeForm.result_note.trim()) body.result_note = closeForm.result_note.trim();
  const res = await send(PRIVACY_API.close(r.id), body);
  if (res === null) return;
  closing.value = null;
  if (working.value === r.id) stopWork();
  done.value = "已結案。";
  await loadRequests();
  await showResult();
}

// --- 處理一筆請求（三步） ---------------------------------------------------------------------

const STEPS = ["找到這個人", "選擇要做什麼", "系統告訴你哪些會刪、哪些依法保留到哪一天"];
const working = ref<number | null>(null);
const step = ref(0);
const subject = shallowRef<SubjectKey | null>(null);
const found = shallowRef<PrivacyLookup | null>(null);
const correcting = ref(false);
const workingRequest = computed(() => requests.value.find((r) => r.id === working.value) ?? null);

function startWork(r: PrivacyRequest): void {
  stopWork();
  working.value = r.id;
}

function stopWork(): void {
  working.value = null;
  step.value = 0;
  subject.value = null;
  found.value = null;
  correcting.value = false;
}

/** 開始新的查找或查找失敗：上一次的結果與停止利用的計畫作廢，回到第 1 步。 */
function onLookupReset(): void {
  subject.value = null;
  found.value = null;
  correcting.value = false;
  step.value = 0;
}

function onFound(key: SubjectKey, result: PrivacyLookup): void {
  subject.value = key;
  found.value = result;
  correcting.value = false;
  step.value = 1;
}

function subjectBody(): Record<string, unknown> | null {
  if (working.value === null || !subject.value) return null;
  return { request_id: working.value, key_kind: subject.value.key_kind, key_value: subject.value.key_value };
}

async function exportSubject(): Promise<void> {
  const body = subjectBody();
  if (!body) return;
  const res = await send(PRIVACY_API.export, body);
  if (res === null) return;
  const token = res.reveal?.download_token;
  if (!token) {
    error.value = "這次沒有拿到下載代碼，請再按一次「匯出給當事人」。";
    await showResult();
    return;
  }
  const failed = await downloadFile(PRIVACY_API.exportDownload(token), SUBJECT_EXPORT_FILENAME);
  if (failed) error.value = failed;
  else done.value = options.value?.export_note ?? "已開始下載當事人資料檔，請交給當事人。";
  await showResult();
}

async function erase(): Promise<void> {
  const body = subjectBody();
  const id = working.value;
  if (!body || id === null) return;
  const res = await send(PRIVACY_API.erase, body);
  if (res === null) return;
  stopWork();
  await loadRequests();
  const note = requests.value.find((r) => r.id === id)?.result_note;
  done.value = note ? `已停止利用並遮蔽：${note}` : "已停止利用並遮蔽。";
  await showResult();
}
</script>

<template>
  <div class="ppage" data-testid="page-privacy">
    <PageHead code="COMPANY · PRIVACY" title="個資請求" lead="當事人要求查詢、更正、停止利用或刪除個人資料時，在這裡登記與處理，並在期限內回覆。" />
    <p v-if="explain" class="priv__explain" data-testid="privacy-explain">{{ explain }}</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <div ref="resultEl" tabindex="-1" class="priv__result">
      <p v-if="error" class="ppage__error" role="alert" data-testid="privacy-error">{{ error }}</p>
      <p v-if="done" class="ppage__ok" role="status" data-testid="privacy-done">{{ done }}</p>
    </div>

    <section class="ppage__section" data-testid="privacy-requests">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">請求清單</h2>
        <button v-if="options && !creating" type="button" class="btn btn--primary btn--sm" :disabled="guard.disabled.value" :title="guard.reason.value ?? undefined" data-testid="privacy-create-open" @click="openCreate">新增請求</button>
      </div>

      <form v-if="creating && options" class="ppage__form" novalidate data-testid="privacy-create" @submit.prevent="create">
        <label class="field">
          <span class="field__label">請求種類</span>
          <select v-model="form.kind" data-testid="privacy-create-kind">
            <option v-for="k in options.request_kinds" :key="k.value" :value="k.value">{{ k.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">收件日期</span>
          <input v-model="form.received_on" type="date" data-testid="privacy-create-received" />
        </label>
        <label class="field">
          <span class="field__label">怎麼確認是當事人本人</span>
          <textarea v-model="form.verification_note" rows="2" maxlength="2000" data-testid="privacy-create-note" />
        </label>
        <label class="field">
          <span class="field__label">當事人的查找方式</span>
          <select v-model="form.key_kind" data-testid="privacy-create-key-kind">
            <option v-for="k in options.key_kinds" :key="k.value" :value="k.value">{{ k.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">查找內容</span>
          <input v-model="form.key_value" type="text" maxlength="200" autocomplete="off" spellcheck="false" data-testid="privacy-create-key-value" />
        </label>
        <p class="ppage__meta">系統只保存查找方式與無法還原的雜湊，不保存你輸入的內容；之後處理時請再輸入一次。</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="busy || guard.disabled.value" data-testid="privacy-create-submit">建立</button>
          <button type="button" class="btn btn--ghost" :disabled="busy" @click="creating = false">取消</button>
        </div>
      </form>

      <p v-if="!loadError && requests.length === 0" class="ppage__empty">還沒有個資請求。</p>
      <ul v-else class="ppage__list">
        <li v-for="r in requests" :key="r.id" class="ppage__row priv__row" :data-testid="`privacy-request-${r.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.kind_label }}</span>
            <span class="ppage__meta">收件 {{ r.received_on }} · 期限 {{ r.due_on }}</span>
            <span v-if="r.days_left !== null" class="ppage__meta" :class="{ priv__overdue: r.days_left < 0 }" data-testid="privacy-days">{{ dueText(r.days_left) }}</span>
            <span v-if="r.result_note" class="ppage__meta">{{ r.result_note }}</span>
          </div>
          <span class="badge" :class="{ 'badge--ok': r.status === 'done', 'badge--warn': r.status === 'open', 'badge--muted': r.status === 'rejected' }">{{ r.status_label }}</span>
          <div v-if="r.status === 'open'" class="ppage__actions">
            <button type="button" class="btn btn--sm" :disabled="guard.disabled.value" :data-testid="`privacy-work-${r.id}`" @click="startWork(r)">處理</button>
            <button type="button" class="btn btn--sm btn--ghost" :disabled="guard.disabled.value" :data-testid="`privacy-close-open-${r.id}`" @click="openClose(r)">結案</button>
          </div>
          <form v-if="closing === r.id && options" class="ppage__form priv__full" novalidate :data-testid="`privacy-close-${r.id}`" @submit.prevent="close(r)">
            <label class="field">
              <span class="field__label">結果</span>
              <select v-model="closeForm.status" data-testid="privacy-close-status">
                <option v-for="s in options.close_statuses" :key="s.value" :value="s.value">{{ s.label }}</option>
              </select>
            </label>
            <label class="field">
              <span class="field__label">說明（選填）</span>
              <textarea v-model="closeForm.result_note" rows="2" maxlength="2000" />
            </label>
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary btn--sm" :disabled="busy || guard.disabled.value" data-testid="privacy-close-submit">結案</button>
              <button type="button" class="btn btn--ghost btn--sm" :disabled="busy" @click="closing = null">取消</button>
            </div>
          </form>
        </li>
      </ul>
    </section>

    <!-- 以請求編號為 key：換處理另一筆請求時整區重建，上一位當事人的查找鍵與結果不會留在畫面上 -->
    <section v-if="workingRequest && options" :key="workingRequest.id" class="ppage__section" data-testid="privacy-work">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">處理：{{ workingRequest.kind_label }}（收件 {{ workingRequest.received_on }}）</h2>
        <button type="button" class="btn btn--ghost btn--sm" :disabled="busy" data-testid="privacy-work-close" @click="stopWork">收起</button>
      </div>
      <StepProgress label="處理步驟" :steps="STEPS" :current="step" />

      <h3 class="priv__step">1. 找到這個人</h3>
      <SubjectLookup :key-kinds="options.key_kinds" :disabled="busy || guard.disabled.value" @found="onFound" @searching="onLookupReset" @cleared="onLookupReset" />

      <template v-if="step >= 1 && found">
        <h3 class="priv__step">2. 選擇要做什麼</h3>
        <p v-if="found.hits.length === 0" class="ppage__meta" data-testid="privacy-nothing">沒有找到這個人的資料，不需要匯出或停止利用。請確認查找內容，或以「結案」回覆當事人。</p>
        <template v-else>
          <p class="ppage__meta">匯出與停止利用時，查找內容要和建立請求時的當事人相同。</p>
          <div class="ppage__actions">
            <button type="button" class="btn" :disabled="busy || guard.disabled.value" data-testid="privacy-export" @click="exportSubject">匯出給當事人</button>
            <button type="button" class="btn" :aria-expanded="correcting" :disabled="busy" data-testid="privacy-correct" @click="correcting = !correcting">更正（連到原紀錄）</button>
            <button type="button" class="btn btn--danger" :disabled="busy || guard.disabled.value" data-testid="privacy-stop-use" @click="step = 2">停止利用並遮蔽</button>
          </div>
        </template>
        <ul v-if="correcting" class="ppage__list" data-testid="privacy-correct-list">
          <li v-for="h in found.hits" :key="`${h.target_table}:${h.target_id}`" class="ppage__row">
            <span class="ppage__name">{{ h.label }} {{ h.display }}</span>
            <RouterLink v-if="h.link" :to="h.link" class="btn btn--sm" data-testid="privacy-correct-link">到原紀錄修改</RouterLink>
            <span v-else class="ppage__meta">這類資料沒有可以修改的頁面</span>
          </li>
          <li v-if="found.hits.length === 0" class="ppage__empty">沒有找到這個人的資料。</li>
        </ul>
      </template>

      <template v-if="step >= 2 && found && found.hits.length > 0">
        <h3 class="priv__step">3. 系統告訴你哪些會刪、哪些依法保留到哪一天</h3>
        <ErasePlan :plan="found.plan" :explain="options.stop_use_explain" :busy="busy" :disabled="guard.disabled.value" :reason="guard.reason.value" @confirm="erase" @cancel="step = 1" />
      </template>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.priv__explain {
  margin: 0 0 var(--gap);
  padding: 10px 14px;
  border-left: 3px solid var(--info);
  background: color-mix(in srgb, var(--info) 8%, var(--surface));
  overflow-wrap: anywhere;
}
.priv__result:focus {
  outline: none;
}
.priv__overdue {
  color: var(--danger);
  font-weight: 600;
}
.priv__full {
  flex: 1 1 100%;
}
.priv__step {
  margin: 16px 0 6px;
  font-size: 1rem;
}
</style>
