<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef, watch } from "vue";
import type { ApiError } from "../../../api/client";
import type { AccountOut, StandardAccountOut } from "../../../api/types";
import { formatTwd } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import {
  ACC_API,
  accountText,
  asApiError,
  fetchAccOptions,
  fetchAccounts,
  fetchRoleTargets,
  fetchStandardAccounts,
  matchesAccount,
  type RoleTarget,
  type AccOption,
  type AccRoleOption,
} from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { invalidateChart } from "./components/useChart";

/**
 * 科目表：依代碼排成樹狀，每個科目有一句白話說明與系統角色（自動記帳記到哪裡）。
 * 可以在某個科目底下新增細項、加入官方科目表的標準科目、移動系統角色與封存（需要 `accounting:settings`）。
 * 錯誤一律顯示後端訊息原文。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const canEdit = computed(() => can("accounting:settings"));

const items = shallowRef<AccountOut[]>([]);
const roles = shallowRef<AccRoleOption[]>([]);
const normalSides = shallowRef<AccOption[]>([]);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const q = ref("");
const showArchived = ref(false);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  try {
    const res = await fetchAccounts(showArchived.value);
    items.value = res.items ?? [];
  } catch (err) {
    loadError.value = asApiError(err, "讀不到科目表，請稍後再試。");
  } finally {
    loading.value = false;
  }
}
async function loadOptions(): Promise<void> {
  try {
    const options = await fetchAccOptions();
    roles.value = options.account_roles;
    normalSides.value = options.normal_sides;
  } catch {
    roles.value = [];
    normalSides.value = [];
  }
}
onMounted(() => {
  void load();
  void loadOptions();
});
watch(showArchived, () => void load());

const byId = computed(() => new Map(items.value.map((a) => [a.id, a])));
function depthOf(a: AccountOut): number {
  let d = 0;
  let p = a.parent_id ? byId.value.get(a.parent_id) : undefined;
  while (p && d < 10) {
    d++;
    p = p.parent_id ? byId.value.get(p.parent_id) : undefined;
  }
  return d;
}
const sorted = computed(() => [...items.value].sort((a, b) => a.code.localeCompare(b.code, "en")));
const shown = computed(() => sorted.value.filter((a) => matchesAccount(a, q.value)));

const roleLabels = computed(() => new Map(roles.value.map((r) => [r.value, r.label])));
function roleLabel(role: string): string {
  return roleLabels.value.get(role) ?? "系統角色";
}

/** 寫入：成功時重讀科目表（共用的科目選擇器也一併重讀）。 */
async function write(method: "POST" | "PATCH", path: string, body: unknown, rowVersion?: number): Promise<Record<string, unknown> | null> {
  if (store.busy) return null;
  error.value = null;
  notice.value = "";
  const res = await store.run<Record<string, unknown>>(method, path, body, { localError: true, recordVersion: rowVersion });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return null;
  }
  invalidateChart();
  await load();
  return res ?? {};
}

// ── 新增細項 ──
const childOf = ref<AccountOut | null>(null);
const child = reactive({ name: "", explanation: "" });
function openChild(a: AccountOut): void {
  closeAll();
  childOf.value = a;
  child.name = "";
  child.explanation = "";
}
async function submitChild(): Promise<void> {
  const parent = childOf.value;
  if (!parent) return;
  if (!child.name.trim()) {
    error.value = asApiError(null, "請填寫細項名稱。");
    return;
  }
  const body: Record<string, unknown> = { parent_id: parent.id, name: child.name.trim() };
  if (child.explanation.trim()) body.explanation = child.explanation.trim();
  const res = await write("POST", ACC_API.accounts, body);
  if (!res) return;
  childOf.value = null;
  const moved = Array.isArray(res.moved_roles) ? (res.moved_roles as string[]) : [];
  notice.value = moved.length
    ? `已新增細項。原本在「${accountText(parent)}」上的${moved.map((r) => `「${roleLabel(r)}」`).join("、")}已移到新的細項。`
    : "已新增細項。";
}

// ── 修改 ──
const editing = ref<AccountOut | null>(null);
const edit = reactive({ name: "", explanation: "", normal_side: "" });
function openEdit(a: AccountOut): void {
  closeAll();
  editing.value = a;
  edit.name = a.name;
  edit.explanation = a.explanation ?? "";
  edit.normal_side = a.normal_side;
}
async function submitEdit(): Promise<void> {
  const a = editing.value;
  if (!a) return;
  const body: Record<string, unknown> = {};
  if (!a.template_code && edit.name.trim() && edit.name.trim() !== a.name) body.name = edit.name.trim();
  if (edit.explanation.trim() !== (a.explanation ?? "")) body.explanation = edit.explanation.trim();
  if (a.normal_side_editable && edit.normal_side && edit.normal_side !== a.normal_side) body.normal_side = edit.normal_side;
  if (Object.keys(body).length === 0) {
    editing.value = null;
    return;
  }
  if (await write("PATCH", ACC_API.account(a.id), body, a.row_version)) editing.value = null;
}

// ── 封存 ──
/** 封存不能復原，先在列上確認一次才送出。 */
const confirmArchive = ref<string | null>(null);
async function archive(a: AccountOut): Promise<void> {
  confirmArchive.value = null;
  if (await write("POST", ACC_API.archiveAccount(a.id), {}, a.row_version)) notice.value = `已封存「${accountText(a)}」。`;
}

// ── 移動系統角色 ──
const moving = ref<{ role: string; from: AccountOut } | null>(null);
const moveTo = ref("");
function openMove(role: string, from: AccountOut): void {
  closeAll();
  moving.value = { role, from };
  moveTo.value = "";
  void loadTargets(role);
}
/** 可以移過去的科目由後端依規則算好（`role-targets`），這裡照列，不另外過濾。 */
const moveTargets = shallowRef<RoleTarget[]>([]);
const targetsLoaded = ref(false);
let targetSeq = 0;
async function loadTargets(role: string): Promise<void> {
  const mine = ++targetSeq;
  targetsLoaded.value = false;
  moveTargets.value = [];
  try {
    const list = await fetchRoleTargets(role);
    if (mine === targetSeq) moveTargets.value = list;
  } catch (err) {
    if (mine === targetSeq) error.value = asApiError(err, "讀不到可以移過去的科目，請稍後再試。");
  } finally {
    if (mine === targetSeq) targetsLoaded.value = true;
  }
}
async function submitMove(): Promise<void> {
  const m = moving.value;
  if (!m) return;
  if (!moveTo.value) {
    error.value = asApiError(null, "請選擇要移到哪個科目。");
    return;
  }
  const target = moveTargets.value.find((t) => t.id === moveTo.value);
  if (await write("POST", ACC_API.moveRole(m.role), { to_account_id: moveTo.value })) {
    moving.value = null;
    notice.value = target ? `已把「${roleLabel(m.role)}」移到「${accountText(target)}」。` : "已移動角色。";
  }
}

// ── 加入官方標準科目 ──
const adding = ref(false);
const stdQ = ref("");
const standard = shallowRef<StandardAccountOut[]>([]);
const stdLoaded = ref(false);
async function searchStandard(): Promise<void> {
  error.value = null;
  try {
    standard.value = (await fetchStandardAccounts(stdQ.value)).items ?? [];
  } catch (err) {
    standard.value = [];
    error.value = asApiError(err, "讀不到官方科目表，請稍後再試。");
  } finally {
    stdLoaded.value = true;
  }
}
function openAdd(): void {
  closeAll();
  adding.value = true;
  stdQ.value = "";
  stdLoaded.value = false;
  void searchStandard();
}
async function addStandard(s: StandardAccountOut): Promise<void> {
  if (await write("POST", ACC_API.accounts, { template_code: s.code })) {
    notice.value = `已加入「${s.code} ${s.name}」。`;
    standard.value = standard.value.filter((x) => x.code !== s.code);
  }
}

function closeAll(): void {
  childOf.value = null;
  editing.value = null;
  moving.value = null;
  adding.value = false;
  error.value = null;
}
</script>

<template>
  <div class="ppage" data-testid="page-acc-accounts">
    <PageHead code="COA" title="科目表" lead="記帳用的科目清單，依官方《商業會計項目表》建立。每個科目都有一句白話說明；系統角色決定自動記帳時記到哪個科目。">
      <button v-if="canEdit" type="button" class="btn" data-testid="acc-add-standard" @click="openAdd">加入標準科目</button>
    </PageHead>

    <p v-if="notice" class="acc-notice" role="status" data-testid="acc-notice">{{ notice }}</p>
    <PlainError :error="error" testid="acc-error" />

    <section v-if="adding" class="ppage__section" data-testid="acc-standard">
      <h2 class="ppage__section-title">加入官方科目表的標準科目</h2>
      <p class="ppage__lead">這裡只列官方表中還沒加入的科目，名稱照官方，不能自行改名。</p>
      <form class="ppage__inline" @submit.prevent="searchStandard">
        <input v-model="stdQ" type="search" maxlength="60" placeholder="輸入代碼或名稱" aria-label="搜尋標準科目" data-testid="acc-standard-q" />
        <button type="submit" class="btn btn--sm">搜尋</button>
        <button type="button" class="btn btn--sm btn--ghost" @click="adding = false">關閉</button>
      </form>
      <p v-if="stdLoaded && standard.length === 0" class="ppage__empty">找不到符合的標準科目。</p>
      <ul class="ppage__list">
        <li v-for="s in standard" :key="s.code" class="ppage__row">
          <span class="ppage__name">{{ s.code }} {{ s.name }}</span>
          <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`acc-standard-add-${s.code}`" @click="addStandard(s)">加入</button>
        </li>
      </ul>
    </section>

    <section v-if="childOf" class="ppage__section">
      <h2 class="ppage__section-title">在「{{ accountText(childOf) }}」底下新增細項</h2>
      <p class="ppage__lead">細項會沿用上一層的類別與說明，代碼由系統依序編排。新增後上一層只用來加總，不能再直接記帳。</p>
      <form class="ppage__form" novalidate data-testid="acc-child-form" @submit.prevent="submitChild">
        <label class="field">
          <span class="field__label">細項名稱 *</span>
          <input v-model="child.name" type="text" maxlength="60" data-testid="acc-child-name" />
        </label>
        <label class="field">
          <span class="field__label">白話說明</span>
          <input v-model="child.explanation" type="text" maxlength="200" placeholder="不填就沿用上一層的說明" data-testid="acc-child-explanation" />
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="acc-child-save">新增細項</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="childOf = null">取消</button>
        </div>
      </form>
    </section>

    <section v-if="editing" class="ppage__section">
      <h2 class="ppage__section-title">修改「{{ accountText(editing) }}」</h2>
      <form class="ppage__form" novalidate data-testid="acc-edit-form" @submit.prevent="submitEdit">
        <label class="field">
          <span class="field__label">名稱</span>
          <input v-model="edit.name" type="text" maxlength="60" :disabled="Boolean(editing.template_code)" data-testid="acc-edit-name" />
          <span v-if="editing.template_code" class="field__hint">這是官方科目表的科目，名稱照官方，不能修改。</span>
        </label>
        <label class="field">
          <span class="field__label">白話說明</span>
          <input v-model="edit.explanation" type="text" maxlength="200" data-testid="acc-edit-explanation" />
        </label>
        <label v-if="editing.normal_side_editable && normalSides.length" class="field">
          <span class="field__label">正常餘額方向</span>
          <select v-model="edit.normal_side" data-testid="acc-edit-normal-side">
            <option v-for="o in normalSides" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
          <span class="field__hint">還沒有傳票前可以修改，例如備抵、累計折舊類的科目改為貸方。</span>
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="acc-edit-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="editing = null">取消</button>
        </div>
      </form>
    </section>

    <section v-if="moving" class="ppage__section">
      <h2 class="ppage__section-title">移動「{{ roleLabel(moving.role) }}」</h2>
      <p class="ppage__lead">
        目前在「{{ accountText(moving.from) }}」。移動後，之後自動記帳的「{{ roleLabel(moving.role) }}」會記到新的科目；已經記好的帳不會變動。
      </p>
      <form class="ppage__form" novalidate data-testid="acc-move-form" @submit.prevent="submitMove">
        <label class="field">
          <span class="field__label">移到</span>
          <select v-model="moveTo" data-testid="acc-move-target">
            <option value="">（請選擇）</option>
            <option v-for="t in moveTargets" :key="t.id" :value="t.id">{{ accountText(t) }}</option>
          </select>
          <span v-if="targetsLoaded && moveTargets.length === 0" class="field__hint">目前沒有可以放這個角色的科目，可以先新增科目或細項再回來移動。</span>
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="acc-move-save">移動</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="moving = null">取消</button>
        </div>
      </form>
    </section>

    <section class="ppage__section">
      <div class="ppage__inline">
        <input v-model="q" type="search" maxlength="60" placeholder="輸入代碼或名稱篩選" aria-label="篩選科目" data-testid="acc-q" />
        <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已封存</label>
      </div>
      <PlainError :error="loadError" testid="acc-load-error" />
      <p v-if="!loading && !loadError && shown.length === 0" class="ppage__empty">沒有符合的科目。</p>
      <ul class="ppage__list">
        <li
          v-for="a in shown"
          :key="a.id"
          class="ppage__row acc-row"
          :class="{ 'is-archived': a.archived }"
          :style="{ paddingLeft: `${depthOf(a) * 1.2}em` }"
          :data-testid="`acc-row-${a.code}`"
        >
          <div class="ppage__main">
            <span class="ppage__name">{{ accountText(a) }}</span>
            <span v-if="a.explanation" class="ppage__meta">{{ a.explanation }}</span>
            <span class="ppage__meta">
              <template v-if="a.category_label">{{ a.category_label }}</template>
              <template v-if="!a.postable"> · 有細項，只用來加總</template>
              <template v-if="a.requires_party"> · 要指定客戶或供應商</template>
              <template v-if="a.archived"> · 已封存</template>
            </span>
            <span v-if="a.system_roles.length" class="acc-roles">
              <span v-for="r in a.system_roles" :key="r" class="acc-role" :data-testid="`acc-role-${r}`">
                {{ roleLabel(r) }}
                <button
                  v-if="canEdit && !a.archived"
                  type="button"
                  class="acc-role__move"
                  :aria-label="`移動「${roleLabel(r)}」到其他科目`"
                  :data-testid="`acc-move-role-${r}`"
                  @click="openMove(r, a)"
                >
                  移動
                </button>
              </span>
            </span>
          </div>
          <span v-if="typeof a.balance === 'number'" class="acc-balance num">{{ formatTwd(a.balance) }}</span>
          <div v-if="canEdit && !a.archived" class="ppage__actions">
            <button v-if="a.allows_children" type="button" class="btn btn--sm" :data-testid="`acc-add-child-${a.code}`" @click="openChild(a)">新增細項</button>
            <button type="button" class="btn btn--sm btn--ghost" :data-testid="`acc-edit-${a.code}`" @click="openEdit(a)">修改</button>
            <template v-if="confirmArchive === a.id">
              <span class="acc-confirm">封存後不能復原，確定嗎？</span>
              <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`acc-archive-confirm-${a.code}`" @click="archive(a)">確定封存</button>
              <button type="button" class="btn btn--sm btn--ghost" @click="confirmArchive = null">取消</button>
            </template>
            <button v-else type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`acc-archive-${a.code}`" @click="confirmArchive = a.id">封存</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-notice {
  margin: 0;
  color: var(--ok);
}
.acc-row.is-archived .ppage__name {
  color: var(--ink-faint);
}
.acc-roles {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 2px;
}
.acc-role {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 0.8rem;
  padding: 1px 8px;
  border: 1px solid color-mix(in srgb, var(--accent) 40%, transparent);
  border-radius: 999px;
}
.acc-role__move {
  background: transparent;
  border: 0;
  padding: 0;
  color: var(--accent);
  cursor: pointer;
  font: inherit;
  text-decoration: underline;
}
.acc-confirm {
  font-size: 0.85rem;
}
.acc-balance {
  min-width: 8em;
  text-align: right;
}
</style>
