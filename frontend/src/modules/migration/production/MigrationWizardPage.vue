<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { MigrationStatus } from "../../../api/types";
import { formatDateTime } from "../../../lib/format";
import { useWorkspaceStore } from "../../../stores/workspace";
import StatusSignal from "../../../ui/StatusSignal.vue";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import PageHead from "../../shared/PageHead.vue";
import MigrationStep from "./MigrationStep.vue";
import { COMPLETE, dateText, fetchStatus, groupSteps, MIGRATION_API, nextMonthFirst, RECONCILE, type StepGroup } from "./migrationApi";
import ReconcilePanel from "./ReconcilePanel.vue";
import { type SignalState, stepState } from "./stepState";

/**
 * 「從舊系統搬資料」精靈（`/erp/migration`）：左側 11 步清單與狀態，右側是選到的那一步。
 * 1. 設定開帳日（從沒改過時預設下個月 1 號；已有過帳單據時不能改）
 * 2–9. 搬遷種類（由後端 `status.steps` 依 `order` 分組；每步有「下載範本」「上傳檔案」「略過」）
 * 10. 核對（`ReconcilePanel`，沒有 `blockers` 才能按下一步）
 * 11. 完成開帳；完成後可以填原因「重新開帳」（`reopen_blocked` 時顯示訊息與後端給的連結）。
 * 步驟、狀態、錯誤訊息都照後端；寫入經 `store.run`，開帳日、完成與重新開帳帶 `If-Match-Record`。
 * 這一頁的按鈕在唯讀期間不另外開放（不在唯讀允許清單，裁定 R-30），由後端回覆唯讀訊息。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();

const status = shallowRef<MigrationStatus | null>(null);
const loadError = ref("");
const selected = ref("");

const OPENING = "opening-date";

async function load(): Promise<void> {
  loadError.value = "";
  try {
    status.value = await fetchStatus();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}
onMounted(() => void load());

const groups = computed<StepGroup[]>(() => groupSteps(status.value?.steps ?? []));
const completed = computed(() => status.value?.opening_status === "completed");
/** 開帳日從沒改過（設定的紀錄版本還是 1）而且還能改：預設下個月 1 號。 */
const openingTouched = computed(() => (status.value ? status.value.row_version > 1 || status.value.opening_date_locked : false));

/**
 * 一步的標題：主要種類的名稱，附屬的種類放在括號裡（例如「商品（含組合商品組成）」）；
 * 主要種類開放而附屬的種類鎖住（例如沒有啟用門市的「會員」）時不列。
 */
function groupTitle(g: StepGroup): string {
  const extra = g.kinds.filter((k) => k !== g.main && (k.status !== "locked" || g.main.status === "locked")).map((k) => k.label);
  return extra.length ? `${g.main.label}（含${extra.join("、")}）` : g.main.label;
}

interface Entry {
  id: string;
  n: number;
  title: string;
  state: SignalState;
  group: StepGroup | null;
}
const entries = computed<Entry[]>(() => {
  if (!status.value) return [];
  const first: Entry = { id: OPENING, n: 1, title: "設定開帳日", state: openingTouched.value ? { tone: "ok", label: "完成" } : { tone: "info", label: "還沒做" }, group: null };
  return [first, ...groups.value.map((g, i) => ({ id: g.main.key, n: i + 2, title: groupTitle(g), state: stepState(g.main), group: g }))];
});
const current = computed<Entry | null>(() => entries.value.find((e) => e.id === selected.value) ?? null);

// 第一次讀到狀態時，選第一個還沒做的步驟
watch(entries, (list) => {
  if (!list.length || list.some((e) => e.id === selected.value)) return;
  selected.value = (list.find((e) => e.state.tone === "info") ?? list[list.length - 1]).id;
});

/* ── 第 1 步：開帳日 ─────────────────────────── */
const openingInput = ref("");
watch(status, (s) => {
  if (s) openingInput.value = openingTouched.value ? s.opening_date : nextMonthFirst();
}, { immediate: true });
const openingError = ref("");
async function saveOpeningDate(): Promise<void> {
  const s = status.value;
  if (!s || store.busy) return;
  openingError.value = "";
  if (!/^\d{4}-\d{2}-01$/.test(openingInput.value)) {
    openingError.value = "開帳日要選某個月的 1 號，例如 2027-01-01。";
    return;
  }
  const res = await store.run("POST", MIGRATION_API.openingDate, { opening_date: openingInput.value }, { recordVersion: s.row_version, localError: true });
  if (res === null) {
    openingError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    await load();
    return;
  }
  await load();
}

/* ── 第 11 步：完成與重新開帳 ─────────────────────────── */
const completeError = ref("");
const reopenReason = ref("");
const reopenError = ref("");
const reopenLinks = ref<{ label: string; path: string }[]>([]);
async function complete(): Promise<void> {
  const s = status.value;
  if (!s || store.busy) return;
  completeError.value = "";
  const res = await store.run("POST", MIGRATION_API.complete, {}, { recordVersion: s.opening_version, localError: true });
  if (res === null) completeError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  await load();
}
async function reopen(): Promise<void> {
  const s = status.value;
  if (!s || store.busy) return;
  reopenError.value = "";
  reopenLinks.value = [];
  if (!reopenReason.value.trim()) {
    reopenError.value = "請填重新開帳的原因。";
    return;
  }
  const res = await store.run("POST", MIGRATION_API.reopen, { reason: reopenReason.value.trim() }, { recordVersion: s.opening_version, localError: true });
  if (res === null) {
    const err = store.lastError;
    reopenError.value = err ? erpErrorMessage(err) : store.error;
    const links = err instanceof ApiError ? err.detail?.links : null;
    if (Array.isArray(links)) reopenLinks.value = links.filter((l): l is { label: string; path: string } => typeof l?.label === "string" && typeof l?.path === "string");
    await load();
    return;
  }
  reopenReason.value = "";
  await load();
}

function select(id: string): void {
  selected.value = id;
}
</script>

<template>
  <div class="ppage" data-testid="page-migration">
    <PageHead code="MIG" title="從舊系統搬資料" lead="把舊系統的商品、客戶、供應商、期初庫存與帳款搬進來，核對無誤後完成開帳；開帳日當天起的交易就在新系統做。" />
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="mig-load-error">{{ loadError }}</p>
    <p v-if="!status && !loadError" class="ppage__meta" role="status">讀取中…</p>

    <p v-if="completed" class="ppage__ok" role="status" data-testid="mig-completed">已經完成開帳{{ status?.completed_at ? `（${formatDateTime(status.completed_at)}）` : "" }}。</p>

    <div v-if="status" class="mig">
      <nav class="mig__nav" aria-label="搬資料的步驟">
        <ol class="mig__steps">
          <li v-for="e in entries" :key="e.id">
            <button
              type="button"
              class="mig__step"
              :class="{ 'is-current': e.id === selected }"
              :aria-current="e.id === selected ? 'step' : undefined"
              :data-testid="`mig-step-${e.id}`"
              @click="select(e.id)"
            >
              <span class="mig__n num" aria-hidden="true">{{ e.n }}</span>
              <span class="mig__title">{{ e.title }}</span>
              <StatusSignal :tone="e.state.tone" :label="e.state.label" />
            </button>
          </li>
        </ol>
      </nav>

      <div class="mig__panel">
        <!-- 第 1 步：開帳日 -->
        <section v-if="current?.id === OPENING" class="ppage__section" data-testid="mig-opening" aria-labelledby="mig-opening-title">
          <h2 id="mig-opening-title" class="ppage__section-title">第 1 步：設定開帳日</h2>
          <p class="ppage__lead">開帳日當天起的交易在新系統做；之前的交易留在舊系統，只把開帳日那天的餘額搬進來。開帳日要是某個月的 1 號。</p>
          <p class="ppage__meta" data-testid="mig-opening-current">目前的開帳日：{{ dateText(status.opening_date) }}</p>
          <p v-if="status.opening_date_locked" class="erp-void" role="status" data-testid="mig-opening-locked">已經有過帳的單據或傳票，開帳日不能再改，否則已經記的帳會落在開帳日之前。</p>
          <form v-else class="ppage__form" @submit.prevent="saveOpeningDate">
            <label class="field">
              <span class="field__label">開帳日</span>
              <input v-model="openingInput" type="date" :disabled="completed || !can('migration:complete')" data-testid="mig-opening-input" />
            </label>
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary" :disabled="store.busy || completed || !can('migration:complete')" data-testid="mig-opening-save">設定開帳日</button>
            </div>
          </form>
          <p v-if="openingError" class="ppage__error" role="alert" data-testid="mig-opening-error">{{ openingError }}</p>
        </section>

        <!-- 第 10 步：核對 -->
        <ReconcilePanel v-else-if="current?.id === RECONCILE" :accounting-enabled="status.accounting_enabled" :completed="completed" @changed="load" @next="select(COMPLETE)" />

        <!-- 第 11 步：完成開帳 -->
        <section v-else-if="current?.id === COMPLETE" class="ppage__section" data-testid="mig-complete" aria-labelledby="mig-complete-title">
          <h2 id="mig-complete-title" class="ppage__section-title">第 {{ current.n }} 步：完成開帳</h2>
          <template v-if="!completed">
            <p class="ppage__lead">核對沒有問題後按「完成開帳」。完成後才能結算開帳月的成本與月結。</p>
            <div class="ppage__actions">
              <button type="button" class="btn btn--primary" :disabled="store.busy || !can('migration:complete')" data-testid="mig-complete-btn" @click="complete">完成開帳</button>
            </div>
            <p v-if="completeError" class="ppage__error" role="alert" data-testid="mig-complete-error">{{ completeError }}</p>
          </template>
          <template v-else>
            <p class="ppage__lead">已經完成開帳。發現搬過來的資料有錯時，可以重新開帳修改，改好再完成一次。</p>
            <form class="ppage__form" data-testid="mig-reopen" @submit.prevent="reopen">
              <label class="field">
                <span class="field__label">重新開帳的原因 *</span>
                <textarea v-model="reopenReason" rows="2" maxlength="200" :disabled="!can('migration:complete')" data-testid="mig-reopen-reason" />
              </label>
              <div class="ppage__actions">
                <button type="submit" class="btn" :disabled="store.busy || !can('migration:complete')" data-testid="mig-reopen-btn">重新開帳</button>
              </div>
            </form>
            <div v-if="reopenError" class="ppage__error" role="alert" data-testid="mig-reopen-error">
              <p>{{ reopenError }}</p>
              <p v-if="reopenLinks.length" class="ppage__actions">
                <RouterLink v-for="l in reopenLinks" :key="l.path" :to="l.path" class="btn btn--ghost btn--sm" data-testid="mig-reopen-link">{{ l.label }}</RouterLink>
              </p>
            </div>
          </template>
        </section>

        <!-- 第 2–9 步：搬遷種類 -->
        <MigrationStep v-else-if="current?.group" :key="current.id" :group="current.group" :n="current.n" :title="current.title" :completed="completed" @changed="load" />
      </div>
    </div>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.mig {
  display: grid;
  gap: var(--gap);
  grid-template-columns: minmax(220px, 280px) minmax(0, 1fr);
  align-items: start;
}
.mig__steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 4px;
}
.mig__step {
  width: 100%;
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 2px 8px;
  align-items: center;
  padding: 8px 10px;
  text-align: left;
  color: var(--ink);
  background: none;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  cursor: pointer;
}
.mig__step > :last-child {
  grid-column: 2;
}
.mig__step.is-current {
  border-color: var(--accent);
  border-left-width: 3px;
}
.mig__step:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}
.mig__n {
  min-width: 1.6em;
  text-align: center;
  color: var(--ink-dim);
}
.mig__title {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.mig__panel {
  min-width: 0;
  display: grid;
  gap: var(--gap);
}
@media (max-width: 759.98px) {
  .mig {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
