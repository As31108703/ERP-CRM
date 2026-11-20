<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from "vue";
import { ApiError, get } from "../../api/client";
import type { AuditEntry, CrmRecord, Page } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useWorkspaceStore } from "../../stores/workspace";
import { useRoute } from "vue-router";
import type { FormField } from "../../ui/FormDialog.vue";
import { COMPANY_API, usePermissions } from "../company/production";
import PageHead from "../shared/PageHead.vue";
import CustomerProfileSection from "./CustomerProfileSection.vue";
import MaskedValue from "../../ui/MaskedValue.vue";
import ListExportButton from "../shared/production/ListExportButton.vue";
import { isMasked } from "../privacy/production/privacyApi";
import { CRM_COLLECTIONS, type CrmCollection } from "./fields";

/**
 * 正式模式的客戶管理：客戶與聯絡人以分頁讀取（`/crm/records`），修改、封存與還原都帶
 * 這筆資料的 `row_version`（`If-Match-Record`）。別人剛改過時（409 record_stale）說明是誰改的，
 * 並提供「重新整理」。沒有刪除，只有封存；封存的資料預設不顯示。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const route = useRoute();

const PAGE = 50;
const API = "/api/v1/crm";

const collection = ref<CrmCollection>("customers");
const q = ref("");
const searched = ref("");
const showArchived = ref(false);
const items = ref<CrmRecord[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const loadError = ref("");
const error = ref("");
const stale = ref("");
/** 聯絡人表單的「所屬客戶」選項與聯絡人清單顯示客戶名稱用。 */
const customerOptions = ref<{ value: string; label: string }[]>([]);

const editing = ref<CrmRecord | null>(null);
const creating = ref(false);
const values = reactive<Record<string, string>>({});
const formEl = ref<HTMLElement | null>(null);

const spec = computed(() => CRM_COLLECTIONS[collection.value]);
/** 「顯示」完整電話的目標種類（後端 `pii.reveal` 登記的客戶與聯絡人）。 */
const revealKind = computed(() => (collection.value === "customers" ? "customer" : "contact"));
const writable = computed(() => can("crm:write"));
const formOpen = computed(() => creating.value || editing.value !== null);
const formFields = computed<FormField[]>(() =>
  spec.value.fields.map((f) => (f.name === "customer_id" ? { ...f, options: customerOptions.value } : f)),
);
/** 每次讀取的序號：換條件之後，舊的回應不再套用。 */
let seq = 0;

function listUrl(next: string | null): string {
  // 游標不綁定集合與搜尋條件：換條件時一律從第一頁重新讀取
  const params = new URLSearchParams({ collection: collection.value });
  if (searched.value) params.set("q", searched.value);
  if (showArchived.value) params.set("include_archived", "true");
  if (next) params.set("cursor", next);
  params.set("limit", String(PAGE));
  return `${API}/records?${params.toString()}`;
}

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = "";
  try {
    const page = await get<Page<CrmRecord>>(listUrl(more ? cursor.value : null));
    if (mine !== seq) return;
    // 翻頁期間被修改的資料會移到最前面，以 id 去重
    const seen = new Set(more ? items.value.map((r) => r.id) : []);
    const fresh = page.items.filter((r) => !seen.has(r.id));
    items.value = more ? [...items.value, ...fresh] : fresh;
    cursor.value = page.next_cursor;
  } catch (err) {
    if (mine === seq) loadError.value = authErrorMessage(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

async function loadCustomerOptions(): Promise<void> {
  try {
    const page = await get<Page<CrmRecord>>(`${API}/records?collection=customers&limit=200`);
    customerOptions.value = page.items.map((c) => ({ value: c.id, label: c.name || "（未命名客戶）" }));
  } catch {
    customerOptions.value = [];
  }
}

function customerName(id: string | null): string {
  if (!id) return "";
  return customerOptions.value.find((o) => o.value === id)?.label ?? "";
}

onMounted(() => {
  void load();
  void openLinked();
});

/**
 * 從個資請求的「更正（連到原紀錄）」進來（`?record={id}`）：讀那一筆（`GET /crm/records/{id}`），
 * 切到它的集合並打開修改表單；沒有修改權限時只切到該集合。網址只有紀錄 id，沒有個資。
 */
async function openLinked(): Promise<void> {
  const id = route.query.record;
  if (typeof id !== "string" || !id) return;
  try {
    const row = await get<CrmRecord>(`${API}/records/${encodeURIComponent(id)}`);
    if (row.collection !== "customers" && row.collection !== "contacts") return;
    collection.value = row.collection;
    await nextTick();
    if (writable.value) openForm(row);
  } catch (err) {
    loadError.value = authErrorMessage(err);
  }
}
watch(collection, (c) => {
  closeForm();
  stale.value = "";
  q.value = "";
  searched.value = "";
  if (c === "contacts") void loadCustomerOptions();
  void load();
});
watch(showArchived, () => void load());

function search(): void {
  searched.value = q.value.trim();
  void load();
}

function openForm(row: CrmRecord | null): void {
  duplicates.value = 0;
  error.value = "";
  stale.value = "";
  editing.value = row;
  creating.value = row === null;
  for (const f of spec.value.fields) {
    const v = row ? row[f.name] : "";
    values[f.name] = typeof v === "string" ? v : "";
  }
  if (collection.value === "contacts" && customerOptions.value.length === 0) void loadCustomerOptions();
  void nextTick(() => formEl.value?.querySelector<HTMLElement>("input, select, textarea")?.focus());
}

function closeForm(): void {
  if (store.busy) return;
  editing.value = null;
  creating.value = false;
  error.value = "";
}

/** 新增時只送有填的欄位；修改時只送有變動的欄位（空白代表清除）。 */
function buildBody(): Record<string, string | null> | string {
  const body: Record<string, string | null> = {};
  for (const f of spec.value.fields) {
    const value = (values[f.name] ?? "").trim();
    if (f.required && !value) return `請填寫「${f.label}」。`;
    if (editing.value) {
      const before = editing.value[f.name];
      const old = typeof before === "string" ? before : "";
      if (value !== old) body[f.name] = value === "" ? null : value;
    } else if (value) {
      body[f.name] = value;
    }
  }
  return body;
}

/** 新增客戶時，email 或電話可能與既有客戶重複：只提示，仍可建立。 */
const duplicates = ref(0);
const profileOpen = ref<string | null>(null);
async function checkDuplicates(): Promise<void> {
  duplicates.value = 0;
  if (collection.value !== "customers" || editing.value) return;
  const params = new URLSearchParams();
  const email = (values.email ?? "").trim();
  const phone = (values.phone ?? "").trim();
  if (email) params.set("email", email);
  if (phone) params.set("phone", phone);
  if (!params.size) return;
  try {
    const res = await get<{ ids: string[] }>(`${API}/customers/duplicates?${params.toString()}`);
    duplicates.value = res.ids.length;
  } catch {
    duplicates.value = 0;
  }
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  stale.value = "";
  const body = buildBody();
  if (typeof body === "string") {
    error.value = body;
    return;
  }
  const row = editing.value;
  if (row && Object.keys(body).length === 0) {
    error.value = "沒有任何變更。";
    return;
  }
  const path = row ? `${API}/${collection.value}/${encodeURIComponent(row.id)}` : `${API}/${collection.value}`;
  const res = await store.run(row ? "PATCH" : "POST", path, body, {
    localError: true,
    ...(row ? { recordVersion: row.row_version } : {}),
  });
  if (res === null) {
    await explain(row);
    return;
  }
  editing.value = null;
  creating.value = false;
  if (collection.value === "customers") customerOptions.value = [];
  await load();
}

async function setArchived(row: CrmRecord, archived: boolean): Promise<void> {
  if (store.busy) return;
  error.value = "";
  stale.value = "";
  const path = `${API}/${collection.value}/${encodeURIComponent(row.id)}/${archived ? "archive" : "restore"}`;
  const res = await store.run("POST", path, {}, { localError: true, recordVersion: row.row_version });
  if (res === null) {
    await explain(row);
    return;
  }
  await load();
}

/** 寫入失敗的說明；別人剛改過時查出是誰（有稽核權限時從操作紀錄找），查不到就說「其他人」。 */
async function explain(row: CrmRecord | null): Promise<void> {
  const err = store.lastError;
  if (row && err instanceof ApiError && err.code === "record_stale") {
    // 409 的 detail 目前只有 current_version，沒有修改者；名字從操作紀錄查
    const name = await editorOf(row.id);
    stale.value = `這筆資料剛被${name ? ` ${name} ` : "其他人"}修改了，請重新整理後再改`;
    return;
  }
  error.value = err ? authErrorMessage(err) : store.error;
}

async function editorOf(id: string): Promise<string | null> {
  if (!can("audit:read")) return null;
  try {
    const page = await get<Page<AuditEntry>>(`${COMPANY_API.audit}?limit=50`);
    const hit = page.items.find((e) => e.target_id === id && e.event_kind !== "auth");
    return hit?.actor?.display_name || null;
  } catch {
    return null;
  }
}

async function refresh(): Promise<void> {
  stale.value = "";
  editing.value = null;
  creating.value = false;
  await load();
}
</script>

<template>
  <div class="ppage crm" data-testid="page-crm-production">
    <PageHead code="CRM" title="客戶管理" lead="記下每一位客戶與聯絡人。資料不會刪除，不再往來的客戶可以封存。">
      <button v-if="writable" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="crm-create" @click="openForm(null)">
        新增{{ spec.noun }}
      </button>
    </PageHead>

    <div class="crm__bar">
      <div class="segmented" role="group" aria-label="資料種類">
        <button type="button" :aria-pressed="collection === 'customers'" data-testid="crm-tab-customers" @click="collection = 'customers'">客戶</button>
        <button type="button" :aria-pressed="collection === 'contacts'" data-testid="crm-tab-contacts" @click="collection = 'contacts'">聯絡人</button>
      </div>
      <form class="crm__search" role="search" @submit.prevent="search">
        <input v-model="q" type="search" maxlength="100" :placeholder="`搜尋${spec.noun}名稱`" :aria-label="`搜尋${spec.noun}名稱`" data-testid="crm-search" />
        <button type="submit" class="btn">搜尋</button>
      </form>
      <label class="ppage__check">
        <input v-model="showArchived" type="checkbox" data-testid="crm-show-archived" />
        顯示已封存
      </label>
      <ListExportButton v-if="collection === 'customers'" url="/api/v1/crm/customers/export" filename="客戶.csv" />
    </div>

    <div v-if="stale" class="ppage__error crm__stale" role="alert" data-testid="crm-stale">
      <span>{{ stale }}</span>
      <button type="button" class="btn btn--sm" data-testid="crm-stale-refresh" @click="refresh">重新整理</button>
    </div>

    <section v-if="formOpen" ref="formEl" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? `修改${spec.noun}` : `新增${spec.noun}` }}</h2>
      <form class="ppage__form" novalidate data-testid="crm-form" @submit.prevent="submit">
        <label v-for="f in formFields" :key="f.name" class="field">
          <span class="field__label">{{ f.label }}<span v-if="f.required" aria-hidden="true"> *</span></span>
          <textarea v-if="f.type === 'textarea'" v-model="values[f.name]" rows="3" :maxlength="f.maxlength" :data-testid="`crm-field-${f.name}`" />
          <select v-else-if="f.type === 'select'" v-model="values[f.name]" :data-testid="`crm-field-${f.name}`">
            <option value="">（不指定）</option>
            <option v-for="o in f.options ?? []" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
          <input v-else v-model="values[f.name]" :type="f.type ?? 'text'" :maxlength="f.maxlength" :data-testid="`crm-field-${f.name}`" @change="f.name === 'email' || f.name === 'phone' ? checkDuplicates() : undefined" />
        </label>
        <p v-if="duplicates > 0" class="ppage__lead" role="status" data-testid="crm-duplicate-hint">
          可能已經有這位客戶了（找到 {{ duplicates }} 筆 email 或電話相同的客戶）。如果確定是不同的客戶，照常儲存即可。
        </p>
        <p v-if="error" class="ppage__error" role="alert" data-testid="crm-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="crm-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="closeForm">取消</button>
        </div>
      </form>
    </section>
    <p v-else-if="error" class="ppage__error" role="alert" data-testid="crm-error">{{ error }}</p>

    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">
        {{ searched ? `找不到符合「${searched}」的${spec.noun}。` : `還沒有${spec.noun}${writable ? `，按「新增${spec.noun}」開始。` : "。"}` }}
      </p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" :class="{ 'crm__archived': r.archived_at }" data-testid="crm-row">
          <div class="ppage__main">
            <span class="ppage__name">
              {{ r.name || `（未命名${spec.noun}）` }}
              <span v-if="r.archived_at" class="badge badge--muted" :data-testid="`crm-archived-${r.id}`">已封存</span>
            </span>
            <span class="ppage__meta">
              <template v-if="collection === 'contacts' && customerName(r.customer_id)">{{ customerName(r.customer_id) }} · </template>
              <MaskedValue v-if="r.phone" :value="r.phone" :target-kind="revealKind" :target-id="r.id" field="phone" :masked="isMasked(r, 'phone')" label="電話" />
              <template v-if="r.phone && r.email"> · </template>{{ r.email ?? "" }}
              <template v-if="!r.phone && !r.email">尚未填寫聯絡方式</template>
            </span>
            <span v-if="r.notes" class="ppage__meta">{{ r.notes }}</span>
            <span class="ppage__meta">最後更新 {{ formatDateTime(r.updated_at) }}</span>
          </div>
          <div v-if="writable" class="ppage__actions">
            <template v-if="r.archived_at">
              <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`crm-restore-${r.id}`" @click="setArchived(r, false)">還原</button>
            </template>
            <template v-else>
              <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`crm-edit-${r.id}`" @click="openForm(r)">修改</button>
              <button type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`crm-archive-${r.id}`" @click="setArchived(r, true)">封存</button>
            </template>
          </div>
          <div v-if="collection === 'customers' && !r.archived_at" class="ppage__actions">
            <button type="button" class="btn btn--sm btn--ghost" :data-testid="`crm-profile-${r.id}`" @click="profileOpen = profileOpen === r.id ? null : r.id">交易資料</button>
          </div>
          <div v-if="profileOpen === r.id" class="crm__profile">
            <CustomerProfileSection :key="r.id" :customer-id="r.id" :writable="writable" />
          </div>
        </li>
      </ul>
      <button v-if="cursor" type="button" class="btn ppage__more" :disabled="loading" data-testid="crm-load-more" @click="load(true)">
        {{ loading ? "讀取中…" : "載入更多" }}
      </button>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.crm__bar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 16px;
  align-items: center;
}
.crm__search {
  display: flex;
  gap: 6px;
  flex: 1 1 240px;
}
.crm__search input {
  flex: 1;
  min-width: 0;
}
.crm__stale {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.crm__profile {
  flex: 1 1 100%;
}
.crm__archived .ppage__name {
  color: var(--ink-dim);
}
</style>
