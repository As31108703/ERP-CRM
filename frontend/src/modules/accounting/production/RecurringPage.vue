<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { RecurringItem, RecurringOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import { actionOf, BK_API, fetchRecurring } from "./components/bookkeeperApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import "../../shared/production/erp.css";

/**
 * 定期傳票（`/erp/accounting/recurring`）：每月固定的傳票（例如折舊、房租），到了設定的日子系統自動產生一張草稿，
 * 確認後再過帳。新增要從一張已過帳的傳票開始（傳票頁的按鈕帶 `?from_voucher_id=` 開到這裡）。
 * 新增、修改、停用的按鈕只照後端的 `create_actions` 與每筆的 `actions`。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();

const data = shallowRef<RecurringOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");

const fromVoucher = computed(() => (typeof route.query.from_voucher_id === "string" ? route.query.from_voucher_id : ""));
const createAction = computed(() => actionOf(data.value?.create_actions, "create"));

async function load(): Promise<void> {
  loadError.value = null;
  try {
    data.value = await fetchRecurring();
  } catch (err) {
    loadError.value = asApiError(err, "讀不到定期傳票，請稍後再試。");
  }
}

/** 新增與修改各用自己的欄位（同時開著也不會互相帶入）。 */
const createForm = reactive<{ name: string; day: string }>({ name: "", day: "" });
const form = reactive<{ id: string; name: string; day: string }>({ id: "", name: "", day: "" });
const createError = ref<ApiError | null>(null);
const formError = ref<ApiError | null>(null);
/** 等使用者再按一次確認停用的那一筆。 */
const archiving = ref("");

function formBody(f: { name: string; day: string }): { name: string; day_of_month: number } | string {
  const name = f.name.trim();
  if (!name) return "請取一個名稱，例如「每月折舊」。";
  const day = Number(f.day.normalize("NFKC").trim());
  if (!Number.isInteger(day) || day <= 0) return "請填每月幾號產生草稿（整數）。";
  return { name, day_of_month: day };
}

async function create(): Promise<void> {
  if (!createAction.value || store.busy) return;
  createError.value = null;
  const body = formBody(createForm);
  if (typeof body === "string") {
    createError.value = asApiError(null, body);
    return;
  }
  const res = await store.run("POST", BK_API.recurring, { from_voucher_id: fromVoucher.value, ...body }, { localError: true });
  if (res === null) {
    createError.value = asApiError(store.lastError, store.error || "沒有建立成功，請再試一次。");
    return;
  }
  createForm.name = "";
  createForm.day = "";
  notice.value = "定期傳票已建立。";
  await router.replace({ query: {} });
  await load();
}

function edit(r: RecurringItem): void {
  form.id = r.id;
  form.name = r.name;
  form.day = String(r.day_of_month);
  formError.value = null;
  notice.value = "";
}

async function update(r: RecurringItem): Promise<void> {
  if (store.busy) return;
  formError.value = null;
  const body = formBody(form);
  if (typeof body === "string") {
    formError.value = asApiError(null, body);
    return;
  }
  const res = await store.run("PATCH", BK_API.recurringOne(r.id), body, { localError: true, recordVersion: r.row_version });
  if (res === null) {
    formError.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  form.id = "";
  notice.value = "已儲存。";
  await load();
}

async function archive(r: RecurringItem): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  archiving.value = "";
  const res = await store.run("POST", BK_API.recurringAction(r.id, "archive"), {}, { localError: true, recordVersion: r.row_version });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有停用成功，請再試一次。");
    return;
  }
  notice.value = `「${r.name}」已停用，之後不會再產生草稿。`;
  await load();
}

const voucherPath = (id: string) => `/erp/accounting/vouchers/${encodeURIComponent(id)}`;
onMounted(load);
</script>

<template>
  <div class="ppage" data-testid="page-recurring">
    <PageHead code="RECUR" title="定期傳票" lead="每月固定的傳票（例如折舊、房租）：到了設定的日子，系統自動產生一張草稿，確認後再過帳。" />
    <PlainError :error="loadError" testid="recurring-load-error" />
    <LoadingNote v-if="!data && !loadError" testid="recurring-loading" />
    <p v-if="notice" class="ppage__ok" role="status" data-testid="recurring-ok">{{ notice }}</p>
    <PlainError :error="error" testid="recurring-error" />

    <section v-if="fromVoucher && createAction" class="ppage__section" data-testid="recurring-create">
      <h2 class="ppage__section-title">{{ createAction.label }}</h2>
      <p v-if="createAction.hint" class="ppage__meta">{{ createAction.hint }}</p>
      <form class="ppage__inline" novalidate @submit.prevent="create">
        <label class="field">
          <span class="field__label">名稱</span>
          <input v-model="createForm.name" maxlength="80" data-testid="recurring-name" />
        </label>
        <label class="field">
          <span class="field__label">每月幾號產生草稿</span>
          <input v-model="createForm.day" inputmode="numeric" data-testid="recurring-day" />
        </label>
        <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="recurring-create-submit">{{ createAction.label }}</button>
      </form>
      <PlainError :error="createError" testid="recurring-form-error" />
    </section>

    <section v-if="data" class="ppage__section">
      <p v-if="!data.items.length" class="ppage__empty">還沒有定期傳票。要新增時，打開一張已過帳的傳票，從那裡建立。</p>
      <ul class="ppage__list" data-testid="recurring-list">
        <li v-for="r in data.items" :key="r.id" class="ppage__row" :data-testid="`recurring-${r.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.name }}</span>
            <span class="ppage__meta">
              每月 {{ r.day_of_month }} 號產生草稿<template v-if="r.next_run_on"> · 下次 {{ r.next_run_on }}</template>
              <template v-if="r.source_voucher"> · 來源 <RouterLink :to="voucherPath(r.source_voucher.id)">{{ r.source_voucher.doc_no }}</RouterLink></template>
            </span>
            <span class="ppage__meta">{{ r.summary }}</span>
            <!-- 提醒（例如上次產生失敗）用提醒的樣式，和其他頁的 warnings 一致；不是這次操作的錯誤 -->
            <span v-for="w in r.warnings ?? []" :key="w.code" class="erp-void" role="status" :data-testid="`recurring-warning-${r.id}`">{{ w.label }}</span>
          </div>
          <div class="ppage__actions">
            <button v-if="actionOf(r.actions, 'update') && form.id !== r.id" type="button" class="btn btn--sm" :data-testid="`recurring-edit-${r.id}`" @click="edit(r)">
              {{ actionOf(r.actions, "update")!.label }}
            </button>
            <button v-if="actionOf(r.actions, 'archive') && archiving !== r.id" type="button" class="btn btn--sm btn--ghost" :data-testid="`recurring-archive-${r.id}`" @click="archiving = r.id">
              {{ actionOf(r.actions, "archive")!.label }}
            </button>
            <template v-if="actionOf(r.actions, 'archive') && archiving === r.id">
              <span class="ppage__meta">停用後不會再產生草稿，確定嗎？</span>
              <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`recurring-archive-confirm-${r.id}`" @click="archive(r)">
                {{ actionOf(r.actions, "archive")!.label }}
              </button>
              <button type="button" class="btn btn--sm btn--ghost" @click="archiving = ''">取消</button>
            </template>
          </div>
          <form v-if="form.id === r.id" class="recurring-edit" novalidate @submit.prevent="update(r)">
            <div class="ppage__inline">
              <label class="field">
                <span class="field__label">名稱</span>
                <input v-model="form.name" maxlength="80" data-testid="recurring-edit-name" />
              </label>
              <label class="field">
                <span class="field__label">每月幾號產生草稿</span>
                <input v-model="form.day" inputmode="numeric" data-testid="recurring-edit-day" />
              </label>
            </div>
            <PlainError :error="formError" testid="recurring-edit-error" />
            <div class="ppage__actions">
              <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="recurring-edit-submit">儲存</button>
              <button type="button" class="btn btn--ghost btn--sm" @click="form.id = ''">取消</button>
            </div>
          </form>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.recurring-edit {
  flex-basis: 100%;
  display: grid;
  gap: 8px;
  max-width: 640px;
}
</style>
