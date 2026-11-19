<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { LogAccount, LogBatchResult, LogCarrier, LogConsignment, LogToShip } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import ConsignmentList from "./ConsignmentList.vue";
import { ACCOUNT_WIZARD_PATH, BATCH_MAX, CREATE_POLL_DEADLINE_MS, CREATE_POLL_MS, fetchToShip, findConsignments, LOG_API, POLL_FAILURES_MAX, storeText, transient } from "./logisticsApi";
import PrintGroups from "./PrintGroups.vue";

/**
 * 超商分頁：待出貨的超商取貨訂單（`GET /logistics/to-ship?group=cvs`）可以勾選多張，「建立超商寄件單」
 * 選物流帳號與寄送方式後送一次（Task 15 `consignment.create_batch`），之後每 2 秒讀一次這幾張寄件單的
 * 狀態（後端 `label`），全部有結果（或讀了 3 分鐘、或讀不到而停止）後，已建立的依物流業者與寄送方式分組
 * 「列印標籤」，以新分頁開啟物流商回傳的頁面。一次最多 100 張。下方是最近的超商託運單（也可以列印）。
 * 可以自動建單的物流帳號：後端帳號的 `capabilities` 有 `create`；寄送方式是那個帳號的 `services`（名稱是後端的）。
 */
const props = defineProps<{ accounts: LogAccount[]; carriers: LogCarrier[] }>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();
const { can } = usePermissions();

const rows = ref<LogToShip[]>([]);
const loaded = ref(false);
const error = ref("");
const selected = reactive(new Set<string>());
const refreshToken = ref(0);

async function load(): Promise<void> {
  error.value = "";
  try {
    rows.value = await fetchToShip("cvs");
    for (const id of [...selected]) if (!rows.value.some((r) => r.channel_order_id === id)) selected.delete(id);
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

const allChecked = computed(() => rows.value.length > 0 && rows.value.every((r) => selected.has(r.channel_order_id)));
function toggleAll(): void {
  if (allChecked.value) selected.clear();
  else for (const r of rows.value) selected.add(r.channel_order_id);
}
function toggle(id: string): void {
  if (selected.has(id)) selected.delete(id);
  else selected.add(id);
}

// ---- 建立寄件單 ----
const creatable = computed(() => props.accounts.filter((a) => a.capabilities.includes("create")));
const composing = ref(false);
const accountId = ref("");
const service = ref("");
const account = computed(() => creatable.value.find((a) => a.id === accountId.value) ?? null);
const createError = ref("");
const rowProblems = ref<{ id: string; text: string }[]>([]);

function startCreate(): void {
  composing.value = true;
  createError.value = "";
  rowProblems.value = [];
  if (!accountId.value && creatable.value.length === 1) accountId.value = creatable.value[0].id;
  pickDefaultService();
}
function pickDefaultService(): void {
  const services = account.value?.services ?? [];
  if (!services.some((s) => s.value === service.value)) service.value = services.length === 1 ? services[0].value : "";
}

/** 後端 422 `detail.rows` 逐張說明（`[{channel_order_id, external_order_id, code, message}]`）。 */
function problemsOf(err: unknown): { id: string; text: string }[] {
  if (!(err instanceof ApiError) || !err.detail) return [];
  const list = (err.detail as { rows?: unknown }).rows;
  if (!Array.isArray(list)) return [];
  return list.flatMap((r, i) => {
    if (!r || typeof r !== "object") return [];
    const row = r as { channel_order_id?: unknown; external_order_id?: unknown; message?: unknown };
    const id = typeof row.channel_order_id === "string" ? row.channel_order_id : String(i);
    const no = typeof row.external_order_id === "string" ? row.external_order_id : "";
    const text = typeof row.message === "string" ? row.message : "";
    return [{ id, text: no ? `${no}：${text}` : text }];
  });
}

/** 超過一次的上限（後端也會擋）：先不送，請使用者少選幾張。 */
const tooMany = computed(() => selected.size > BATCH_MAX);

async function create(): Promise<void> {
  if (store.busy || !selected.size || tooMany.value) return;
  if (!account.value || !service.value) {
    createError.value = "請選擇物流帳號與寄送方式。";
    return;
  }
  createError.value = "";
  rowProblems.value = [];
  const ids = rows.value.map((r) => r.channel_order_id).filter((id) => selected.has(id));
  const res = await store.run<LogBatchResult>("POST", LOG_API.batch, { channel_order_ids: ids, logistics_account_id: account.value.id, service: service.value }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    createError.value = err ? erpErrorMessage(err) : store.error;
    rowProblems.value = problemsOf(err);
    return;
  }
  composing.value = false;
  selected.clear();
  startProgress(res.consignment_ids ?? []);
  void load();
  emit("changed");
}

// ---- 建立進度 ----
const created = ref<string[]>([]);
const progress = ref<Map<string, LogConsignment>>(new Map());
const progressError = ref("");
const pollStopped = ref(false);
/** 讀了 3 分鐘還有建立中的：停止自動更新（背景仍會繼續建立）。 */
const timedOut = ref(false);
let timer: ReturnType<typeof setTimeout> | null = null;
let alive = true;
let failures = 0;
let deadline = 0;

/** 後端說還在建立中（`creating`）的以外，其他（已建立、失敗等）都算有結果。 */
const settled = (c: LogConsignment | undefined) => Boolean(c && !c.creating);
const doneCount = computed(() => created.value.filter((id) => settled(progress.value.get(id))).length);
const finished = computed(() => created.value.length > 0 && doneCount.value === created.value.length);
/** 可以列印的：後端說可以列印（`can_print`）的寄件單；建立結束或停止自動更新後才顯示。 */
const printable = computed(() => created.value.map((id) => progress.value.get(id)).filter((c): c is LogConsignment => Boolean(c?.can_print)));
const pending = computed(() => created.value.length - doneCount.value);
const showPrint = computed(() => finished.value || pollStopped.value || timedOut.value);

function stop(): void {
  if (timer) clearTimeout(timer);
  timer = null;
}

function startProgress(ids: string[]): void {
  stop();
  created.value = ids;
  progress.value = new Map();
  progressError.value = "";
  pollStopped.value = false;
  timedOut.value = false;
  failures = 0;
  deadline = Date.now() + CREATE_POLL_DEADLINE_MS;
  if (ids.length) void poll();
}

async function poll(): Promise<void> {
  timer = null;
  if (!alive) return;
  try {
    progress.value = await findConsignments("cvs", created.value);
    failures = 0;
    progressError.value = "";
  } catch (err) {
    failures++;
    progressError.value = erpErrorMessage(err);
    if (!transient(err) || failures >= POLL_FAILURES_MAX) {
      pollStopped.value = true;
      return;
    }
  }
  if (!alive) return;
  if (finished.value) {
    refreshToken.value++;
    void load();
    emit("changed");
    return;
  }
  if (Date.now() >= deadline) {
    timedOut.value = true;
    refreshToken.value++;
    return;
  }
  timer = setTimeout(() => void poll(), CREATE_POLL_MS);
}

onMounted(() => void load());
onBeforeUnmount(() => {
  alive = false;
  stop();
});
</script>

<template>
  <div class="logp" data-testid="cvs-panel">
    <section class="ppage__section">
      <h2 class="ppage__section-title">待出貨的超商取貨訂單</h2>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!rows.length" class="ppage__empty" data-testid="cvs-empty">目前沒有待出貨的超商取貨訂單。</p>
      <template v-else>
        <div class="logp__bar">
          <label v-if="can('logistics:write')" class="ppage__check">
            <input type="checkbox" :checked="allChecked" data-testid="cvs-select-all" @change="toggleAll" />
            <span>全選（已選 {{ selected.size }} 張）</span>
          </label>
          <button v-if="can('logistics:write')" type="button" class="btn btn--primary" :disabled="!selected.size || tooMany || store.busy" data-testid="cvs-create-open" @click="startCreate">建立超商寄件單</button>
        </div>
        <p v-if="tooMany" class="ppage__error" role="alert" data-testid="cvs-too-many">一次最多建立 {{ BATCH_MAX }} 張寄件單，目前選了 {{ selected.size }} 張，請少選幾張再建立。</p>

        <form v-if="composing" class="logp__compose" novalidate data-testid="cvs-create-form" @submit.prevent="create">
          <p v-if="!creatable.length" class="ppage__meta" data-testid="cvs-no-account">
            還沒有可以自動建立寄件單的物流帳號。
            <RouterLink v-if="can('logistics:manage')" :to="ACCOUNT_WIZARD_PATH">新增物流帳號</RouterLink>
            <template v-else>請有物流設定權限的人先新增可以自動建單的物流帳號。</template>
          </p>
          <template v-else>
            <label class="field">
              <span class="field__label">物流帳號</span>
              <select v-model="accountId" data-testid="cvs-account" @change="pickDefaultService">
                <option value="" disabled>請選擇</option>
                <option v-for="a in creatable" :key="a.id" :value="a.id">{{ a.display_name }}（{{ a.provider_label }}・{{ a.status_label }}）</option>
              </select>
            </label>
            <label v-if="account" class="field">
              <span class="field__label">寄送方式</span>
              <select v-model="service" data-testid="cvs-service">
                <option value="" disabled>請選擇</option>
                <option v-for="s in account.services" :key="s.value" :value="s.value">{{ s.label }}</option>
              </select>
            </label>
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary" :disabled="store.busy || tooMany" data-testid="cvs-create-submit">建立 {{ selected.size }} 張寄件單</button>
              <button type="button" class="btn" @click="composing = false">取消</button>
            </div>
          </template>
          <p v-if="createError" class="ppage__error" role="alert" data-testid="cvs-create-error">{{ createError }}</p>
          <ul v-if="rowProblems.length" class="logp__problems" data-testid="cvs-create-problems">
            <li v-for="p in rowProblems" :key="p.id">{{ p.text }}</li>
          </ul>
        </form>

        <ul class="ppage__list">
          <li v-for="r in rows" :key="r.channel_order_id" class="ppage__row" :data-testid="`cvs-row-${r.channel_order_id}`">
            <label class="ppage__check logp__pick">
              <input v-if="can('logistics:write')" type="checkbox" :checked="selected.has(r.channel_order_id)" :data-testid="`cvs-pick-${r.channel_order_id}`" @change="toggle(r.channel_order_id)" />
              <span class="ppage__main">
                <span class="ppage__name">{{ r.external_order_id }}</span>
                <span class="ppage__meta">
                  {{ r.account_label ?? "" }}<template v-if="r.recipient_name">・{{ r.recipient_name }}</template><template v-if="r.cvs_store">・{{ storeText(r.cvs_store, carriers) }}</template><template v-if="r.cod_amount">・代收 {{ r.cod_amount.toLocaleString("en-US") }} 元</template>
                </span>
              </span>
            </label>
          </li>
        </ul>
      </template>
    </section>

    <section v-if="created.length" class="ppage__section" data-testid="cvs-progress">
      <h2 class="ppage__section-title">建立進度：{{ doneCount }}／{{ created.length }}</h2>
      <ul class="ppage__list">
        <li v-for="id in created" :key="id" class="ppage__row" :data-testid="`cvs-progress-${id}`">
          <span class="ppage__main">
            <span class="ppage__name">{{ progress.get(id)?.external_order_id ?? "" }}</span>
            <span class="ppage__meta">{{ progress.get(id)?.label ?? "建立中…" }}</span>
          </span>
        </li>
      </ul>
      <p v-if="progressError" class="ppage__error" role="alert">{{ progressError }}</p>
      <p v-if="pollStopped" class="ppage__error" role="alert" data-testid="cvs-poll-stopped">讀不到建立進度，已停止自動更新；背景仍會繼續建立，稍後可以在下面「最近的超商託運單」列印。</p>
      <p v-if="timedOut" class="erp-void" role="status" data-testid="cvs-poll-timeout">還有 {{ pending }} 張在建立中，背景會繼續；已停止自動更新，稍後可以在下面「最近的超商託運單」列印。</p>
      <template v-if="showPrint">
        <PrintGroups v-if="printable.length" :items="printable" testid="cvs-print" />
        <p v-else class="ppage__meta" data-testid="cvs-print-none">目前沒有建立成功的寄件單可以列印。</p>
      </template>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">最近的超商託運單</h2>
      <ConsignmentList group="cvs" printable :refresh-token="refreshToken" @changed="load" />
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.logp {
  display: grid;
  gap: calc(var(--gap) * 1.25);
}
.logp__bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  align-items: center;
  justify-content: space-between;
}
.logp__compose {
  display: grid;
  gap: 8px;
  max-width: 560px;
  padding: 10px 12px;
  border: 1px dashed var(--line);
}
.logp__problems {
  margin: 0;
  padding-left: 1.2em;
  color: var(--danger);
}
.logp__pick {
  align-items: flex-start;
  width: 100%;
}
@media (max-width: 760px) {
  .logp__bar .btn {
    width: 100%;
  }
}
</style>
