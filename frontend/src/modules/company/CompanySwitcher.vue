<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { authErrorMessage } from "../../lib/authErrors";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import { rolesText } from "./production";

/**
 * 頂列的公司切換器：顯示目前的公司，點開可以換到其他公司、建立新公司。
 * 切換流程（同 Task 9）：後端記住新公司並換 csrf → 丟掉上一家公司的資料（未確認的寫入一併丟掉）
 * → 重新讀取這家公司 → 回到首頁。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const open = ref(false);
const busy = ref(false);
const error = ref("");
const root = ref<HTMLElement | null>(null);

/** 目前公司的名稱：自己的公司取清單，記帳士進入的客戶公司取 view。 */
const current = computed(() => auth.activeCompany?.name || store.companyView?.company.name || "");
const label = computed(() => current.value || (auth.firms.length ? "還沒進入公司" : "選擇公司"));

function onDocPointer(event: PointerEvent): void {
  const t = event.target as Node | null;
  if (t && !root.value?.contains(t)) close();
}
function onDocKey(event: KeyboardEvent): void {
  if (event.key === "Escape") close();
}
function toggle(): void {
  if (open.value) {
    close();
    return;
  }
  error.value = "";
  open.value = true;
  document.addEventListener("pointerdown", onDocPointer);
  document.addEventListener("keydown", onDocKey);
}
function close(): void {
  open.value = false;
  document.removeEventListener("pointerdown", onDocPointer);
  document.removeEventListener("keydown", onDocKey);
}
onBeforeUnmount(close);

async function choose(id: string): Promise<void> {
  if (busy.value) return;
  if (id === auth.activeCompanyId) {
    close();
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    await auth.switchCompany(id);
    store.reset();
    close();
    await store.ready();
    await router.replace({ path: "/overview", force: true });
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div ref="root" class="csw">
    <button
      type="button"
      class="btn btn--ghost csw__toggle"
      :aria-expanded="open"
      aria-haspopup="menu"
      data-testid="company-switcher"
      :title="current ? `目前公司：${current}` : '選擇公司'"
      @click="toggle"
    >
      <span class="csw__name">{{ label }}</span>
      <span v-if="auth.inClientCompany" class="badge csw__tag">記帳客戶</span>
      <svg viewBox="0 0 24 24" class="csw__chev" aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
    </button>
    <div v-if="open" class="csw__menu" role="menu" aria-label="切換公司" data-erpcrm-dialog>
      <p class="csw__title">我的公司</p>
      <p v-if="auth.companies.length === 0" class="csw__empty">還沒有自己的公司。</p>
      <button
        v-for="c in auth.companies"
        :key="c.id"
        type="button"
        role="menuitemradio"
        class="csw__item"
        :aria-checked="c.id === auth.activeCompanyId"
        :disabled="busy"
        :data-testid="`switch-company-${c.id}`"
        @click="choose(c.id)"
      >
        <span class="csw__item-name">{{ c.name }}</span>
        <span class="csw__item-meta">{{ rolesText(c.roles) }}</span>
      </button>
      <p v-if="error" class="csw__error" role="alert">{{ error }}</p>
      <div class="csw__links">
        <RouterLink v-for="f in auth.isCloud ? auth.firms : []" :key="f.id" :to="`/firm/${f.id}`" class="csw__link" @click="close">
          {{ f.name }}的客戶清單
        </RouterLink>
        <RouterLink to="/company/new" class="csw__link" data-testid="switcher-create-company" @click="close">＋ 建立新公司</RouterLink>
        <RouterLink v-if="auth.isCloud && auth.firms.length === 0" to="/firm/new" class="csw__link" @click="close">
          ＋ 我是記帳士，建立事務所
        </RouterLink>
      </div>
    </div>
  </div>
</template>

<style scoped>
.csw {
  position: relative;
  min-width: 0;
}
.csw__toggle {
  max-width: min(42vw, 320px);
  gap: 6px;
}
.csw__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}
.csw__tag {
  flex-shrink: 0;
}
.csw__chev {
  width: 14px;
  height: 14px;
  flex-shrink: 0;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
}
.csw__menu {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  z-index: 40;
  display: grid;
  gap: 4px;
  width: min(320px, 90vw);
  padding: 10px;
  background: var(--surface);
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  box-shadow: 0 12px 32px color-mix(in srgb, var(--bg-deep) 60%, transparent);
}
.csw__title {
  margin: 0 4px 4px;
  font-size: 0.75rem;
  color: var(--ink-faint);
}
.csw__empty {
  margin: 0 4px;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.csw__item {
  display: grid;
  gap: 2px;
  text-align: left;
  padding: 8px 10px;
  font: inherit;
  color: var(--ink);
  background: transparent;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  cursor: pointer;
}
.csw__item:hover:not(:disabled),
.csw__item:focus-visible {
  background: color-mix(in srgb, var(--accent) 10%, transparent);
}
.csw__item[aria-checked="true"] {
  border-color: color-mix(in srgb, var(--accent) 45%, transparent);
}
.csw__item-meta {
  font-size: 0.78rem;
  color: var(--ink-dim);
}
.csw__error {
  margin: 0;
  padding: 6px 10px;
  font-size: 0.85rem;
  border-left: 3px solid var(--danger);
}
.csw__links {
  display: grid;
  gap: 2px;
  margin-top: 4px;
  padding-top: 6px;
  border-top: 1px solid var(--line);
}
.csw__link {
  padding: 6px 10px;
  font-size: 0.88rem;
  color: var(--accent);
  text-decoration: none;
}
.csw__link:hover {
  text-decoration: underline;
}
</style>
