<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { get } from "../../api/client";
import type { AuditEntry, CompanyEngagement, CompanyMember, CrmRecord, Page } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import PageHead from "../shared/PageHead.vue";
import { actionLabel, auditSentence, changeLines, type AuditContext } from "./auditText";
import { COMPANY_API, usePermissions } from "./production";

/**
 * 操作紀錄（需要 audit:read）：誰在什麼時候做了什麼，以白話句子列出，新的在前。
 * 可以依人員與日期篩選；個資欄位只顯示「已變更」。
 */
const auth = useAuthStore();
const { can } = usePermissions();

const PAGE = 50;
/** 查客戶名稱時最多讀幾頁（每頁 200 筆）。 */
const NAME_PAGES = 5;

const items = ref<AuditEntry[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");
const open = reactive(new Set<number>());
const members = ref<CompanyMember[]>([]);
const filter = reactive({ account: "", event: "", from: "", to: "" });
/**
 * 篩選選單的選項由已載入的紀錄累積而來（不另外維護動作或人員清單）：
 * 動作是出現過的 `event`，人員是目前成員加上紀錄中出現過的人（記帳士、已離開的成員）。
 * 篩選之後結果變少，已出現過的選項仍保留。
 */
const seenActions = reactive(new Map<string, string>());
const seenActors = reactive(new Map<string, string>());

const actionOptions = computed(() => [...seenActions].map(([value, label]) => ({ value, label })));
const personOptions = computed(() => {
  const out = new Map<string, string>();
  for (const m of members.value) out.set(m.account_id, m.display_name || m.email);
  for (const [id, name] of seenActors) if (!out.has(id)) out.set(id, name);
  return [...out].map(([value, label]) => ({ value, label }));
});

function remember(entries: AuditEntry[]): void {
  for (const e of entries) {
    if (!seenActions.has(e.event)) seenActions.set(e.event, actionLabel(e));
    if (e.actor && !seenActors.has(e.actor.id)) seenActors.set(e.actor.id, e.actor.display_name || "（未命名）");
  }
}

const firmNames = reactive(new Map<string, string>());
const customerNames = reactive(new Map<string, string>());
let firmsLoaded = false;
let customersLoaded = false;

const ctx: AuditContext = {
  firmName: (id) => firmNames.get(id) ?? auth.firms.find((f) => f.id === id)?.name ?? null,
  // 只顯示客戶（公司或商號）的名稱；聯絡人的姓名是個資，不放進句子
  targetName: (kind, id) => (kind === "customer" ? (customerNames.get(id) ?? null) : null),
};

function query(next: string | null): string {
  const params = new URLSearchParams();
  if (filter.account) params.set("account", filter.account);
  if (filter.event) params.set("event", filter.event);
  if (filter.from) params.set("from", localMidnight(filter.from, 0));
  if (filter.to) params.set("to", localMidnight(filter.to, 1));
  if (next) params.set("cursor", next);
  params.set("limit", String(PAGE));
  return `${COMPANY_API.audit}?${params.toString()}`;
}

/**
 * 日期換成使用者時區的午夜（後端把沒有時區的日期當成 UTC，所以送完整的時間）。
 * 「到某天」包含那一天：後端的 to 不含，所以送隔天的午夜（`addDays` = 1）。
 */
function localMidnight(day: string, addDays: number): string {
  const d = new Date(`${day}T00:00:00`);
  d.setDate(d.getDate() + addDays);
  return d.toISOString();
}

async function load(more = false): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const page = await get<Page<AuditEntry>>(query(more ? cursor.value : null));
    items.value = more ? [...items.value, ...page.items] : page.items;
    cursor.value = page.next_cursor;
    remember(page.items);
    if (!more) open.clear();
    await resolveNames(page.items);
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    loading.value = false;
  }
}

/** 稽核紀錄只有 id：事務所名稱從委任清單查，客戶名稱從客戶清單查（查不到就不顯示名稱）。 */
async function resolveNames(entries: AuditEntry[]): Promise<void> {
  const tasks: Promise<void>[] = [];
  if (!firmsLoaded && entries.some((e) => e.firm && !e.firm.name) && auth.isCloud && can("company:manage_engagements")) {
    firmsLoaded = true;
    tasks.push(
      get<{ engagements: CompanyEngagement[] }>(COMPANY_API.engagements)
        .then((res) => {
          for (const e of res.engagements ?? []) firmNames.set(e.firm.id, e.firm.name);
        })
        .catch(() => undefined),
    );
  }
  if (!customersLoaded && entries.some((e) => e.target_kind === "customer") && can("crm:read")) {
    customersLoaded = true;
    tasks.push(loadCustomerNames());
  }
  await Promise.all(tasks);
}

async function loadCustomerNames(): Promise<void> {
  let next: string | null = null;
  for (let i = 0; i < NAME_PAGES; i++) {
    const params = new URLSearchParams({ collection: "customers", include_archived: "true" });
    if (next) params.set("cursor", next);
    params.set("limit", "200");
    try {
      const page: Page<CrmRecord> = await get<Page<CrmRecord>>(`/api/v1/crm/records?${params.toString()}`);
      for (const r of page.items) if (r.name) customerNames.set(r.id, r.name);
      next = page.next_cursor;
    } catch {
      return;
    }
    if (!next) return;
  }
}

function toggle(i: number): void {
  if (open.has(i)) open.delete(i);
  else open.add(i);
}

function apply(): void {
  void load();
}

function clearFilter(): void {
  filter.account = "";
  filter.event = "";
  filter.from = "";
  filter.to = "";
  void load();
}

onMounted(async () => {
  get<{ members: CompanyMember[] }>(COMPANY_API.members)
    .then((res) => (members.value = res.members ?? []))
    .catch(() => undefined);
  await load();
});
</script>

<template>
  <div class="ppage" data-testid="page-audit">
    <PageHead code="COMPANY · LOG" title="操作紀錄" lead="誰在什麼時候改了什麼。紀錄只能新增，任何人都不能修改或刪除。" />

    <section class="ppage__section">
      <form class="ppage__inline" @submit.prevent="apply">
        <label class="field">
          <span class="field__label">人員</span>
          <select v-model="filter.account" data-testid="audit-filter-account">
            <option value="">所有人</option>
            <option v-for="p in personOptions" :key="p.value" :value="p.value">{{ p.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">動作</span>
          <select v-model="filter.event" data-testid="audit-filter-event">
            <option value="">所有動作</option>
            <option v-for="a in actionOptions" :key="a.value" :value="a.value">{{ a.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">從</span>
          <input v-model="filter.from" type="date" data-testid="audit-filter-from" />
        </label>
        <label class="field">
          <span class="field__label">到</span>
          <input v-model="filter.to" type="date" data-testid="audit-filter-to" />
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="loading">篩選</button>
          <button type="button" class="btn btn--ghost" :disabled="loading" @click="clearFilter">清除</button>
        </div>
      </form>
    </section>

    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>

    <section class="ppage__section">
      <p v-if="!loading && items.length === 0" class="ppage__empty">這段期間沒有紀錄。</p>
      <ul class="ppage__list">
        <li v-for="(e, i) in items" :key="`${e.at}-${i}`" class="ppage__row audit__row" data-testid="audit-row">
          <div class="ppage__main">
            <span class="audit__sentence" data-testid="audit-sentence">{{ auditSentence(e, ctx) }}</span>
            <span class="ppage__meta">{{ formatDateTime(e.at) }}</span>
          </div>
          <button type="button" class="btn btn--sm btn--ghost" :aria-expanded="open.has(i)" data-testid="audit-detail-toggle" @click="toggle(i)">
            {{ open.has(i) ? "收起" : "明細" }}
          </button>
          <div v-if="open.has(i)" class="audit__detail">
            <ul v-if="changeLines(e).length" class="audit__changes" data-testid="audit-changes">
              <li v-for="line in changeLines(e)" :key="line">{{ line }}</li>
            </ul>
            <p v-else class="ppage__meta">沒有欄位變動。</p>
            <p class="ppage__meta">來源：{{ e.ip || "不明" }}{{ e.user_agent ? ` · ${e.user_agent}` : "" }}</p>
          </div>
        </li>
      </ul>
      <button v-if="cursor" type="button" class="btn ppage__more" :disabled="loading" data-testid="audit-load-more" @click="load(true)">
        {{ loading ? "讀取中…" : "載入更早的紀錄" }}
      </button>
    </section>
  </div>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.audit__sentence {
  overflow-wrap: anywhere;
}
.audit__detail {
  flex: 1 1 100%;
  display: grid;
  gap: 4px;
  padding: 8px 10px;
  background: var(--bg-deep);
  border-radius: var(--radius-sm);
}
.audit__changes {
  margin: 0;
  padding-left: 1.2em;
}
</style>
