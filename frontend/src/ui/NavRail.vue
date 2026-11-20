<script setup lang="ts">
import { computed, nextTick, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { GuideStepView } from "../api/types";
import { useAuthStore } from "../stores/auth";
import { useGuideStore } from "../stores/guide";
import { useWorkspaceStore } from "../stores/workspace";
import { safeLocal } from "../lib/storage";
import { ERP_NAV, erpNavGroups } from "../modules/shared/production/routes";
import { ICONS, MODULE_LABELS } from "./icons";

/**
 * 艦橋導覽軌：桌面為左側軌道（分組），760px 以下收成底部列。
 * 新手引導模式：上方是依序排列的步驟清單，其他功能收在下方「其他功能」，淡化但仍可點。
 */

interface NavItem {
  key: string;
  label: string;
  to: string;
  icon: string;
  testid?: string;
}

interface NavGroup {
  title: string;
  code: string;
  items: NavItem[];
  dim?: boolean;
  testid?: string;
  /** 可收合的分組（例如「會計」）：`key` 是記住展開狀態用的鍵，`defaultOpen` 照後端的 `nav_open_groups`。 */
  collapse?: { key: string; defaultOpen: boolean };
}

const store = useWorkspaceStore();
const guide = useGuideStore();
const route = useRoute();
const auth = useAuthStore();

/**
 * 正式模式的選單：只列目前公司權限允許的項目，模擬專用的功能一律不顯示。
 * 有記帳事務所的帳號另有事務所的項目（客戶清單是記帳士的首頁）。
 */
const productionGroups = computed<NavGroup[]>(() => {
  const groups: NavGroup[] = [];
  const view = store.companyView;
  if (auth.activeCompanyId && view) {
    const perms = new Set(view.permissions);
    // 記帳士在客戶公司時，首頁是事務所的客戶清單（列在下方事務所的項目）
    const items: NavItem[] = auth.inClientCompany ? [] : [{ key: "overview", label: "首頁", to: "/overview", icon: "overview" }];
    if (view.modules.includes("crm") && perms.has("crm:read")) items.push({ key: "m-crm", label: "客戶管理", to: "/m/crm", icon: "crm" });
    if (perms.has("company:read")) {
      items.push({ key: "company", label: "公司資料", to: "/company", icon: "company" });
      items.push({ key: "members", label: "成員與權限", to: "/company/members", icon: "members" });
    }
    if (auth.isCloud && perms.has("company:manage_engagements")) {
      items.push({ key: "engagements", label: "委任記帳", to: "/company/engagements", icon: "engagements" });
    }
    if (perms.has("audit:read")) items.push({ key: "audit", label: "操作紀錄", to: "/company/audit", icon: "audit", testid: "audit-nav" });
    // SP6：方案與帳單（含完整資料匯出包）與支援授權只在雲端版；自架版的匯出包另有一頁
    // 方案與帳單只在訂閱已啟用時出現（後端的 nav_features 含 billing，雲端版設定了營運公司）
    // 完整資料匯出包放在方案與帳單裡；沒有方案與帳單的入口（自架版，或雲端版還沒開放訂閱）時另列一項
    const billingNav = auth.isCloud && perms.has("billing:manage") && (view.nav_features ?? []).includes("billing");
    if (billingNav) items.push({ key: "billing", label: "方案與帳單", to: "/company/billing", icon: "wallets", testid: "billing-nav" });
    if (!billingNav && perms.has("company:export")) items.push({ key: "export", label: "完整資料匯出包", to: "/company/export", icon: "reports", testid: "export-nav" });
    if (auth.isCloud && perms.has("support:grant")) items.push({ key: "support", label: "支援授權", to: "/company/support", icon: "members", testid: "support-nav" });
    // SP6 Task 22：系統授權（自架版、老闆）與個資請求（老闆與會計）
    if (auth.deployment === "self_hosted" && perms.has("license:manage")) items.push({ key: "license", label: "系統授權", to: "/company/license", icon: "settings", testid: "license-nav" });
    if (perms.has("privacy:manage")) items.push({ key: "privacy", label: "個資請求", to: "/company/privacy", icon: "audit", testid: "privacy-nav" });
    groups.push({ title: view.company.name || "公司", code: "CO", items });
  }
  if (auth.activeCompanyId && view) {
    // 進銷存：依公司啟用的模組與角色權限分組，沒有可看項目的群組不顯示。
    // 可收合分組預設展開與否只照後端給的 nav_open_groups，不對照角色
    const openGroups = view.nav_open_groups ?? [];
    for (const g of erpNavGroups(ERP_NAV, view)) {
      groups.push({
        title: g.title,
        code: g.code,
        items: g.items.map((i) => ({ key: i.key, label: i.label, to: i.to, icon: i.icon ?? i.module })),
        testid: `nav-group-${g.group}`,
        collapse: g.collapsible ? { key: g.group, defaultOpen: openGroups.includes(g.group) } : undefined,
      });
    }
  }
  if (auth.isCloud) {
    for (const firm of auth.firms) {
      const items: NavItem[] = [{ key: `firm-${firm.id}`, label: "客戶清單", to: `/firm/${firm.id}`, icon: "clients" }];
      if (firm.role === "firm_owner") {
        items.push({ key: `firm-eng-${firm.id}`, label: "委任與邀請", to: `/firm/${firm.id}/engagements`, icon: "engagements" });
      }
      items.push({ key: `firm-mem-${firm.id}`, label: "事務所同仁", to: `/firm/${firm.id}/members`, icon: "firm" });
      groups.push({ title: firm.name, code: "FIRM", items });
    }
  }
  return groups;
});

/** 完整模式的選單；引導模式的「其他功能」也由它攤平而來，不另外維護清單。 */
const fullGroups = computed<NavGroup[]>(() => {
  if (auth.isProduction) return productionGroups.value;
  const ws = store.view?.workspace;
  if (!ws) {
    return [
      {
        title: "啟航",
        code: "SYS",
        items: [
          { key: "build", label: "快速上手", to: "/build", icon: "build" },
          { key: "design", label: "主題圖庫", to: "/design", icon: "design" },
          { key: "capabilities", label: "功能地圖", to: "/capabilities", icon: "capabilities" },
          { key: "blueprint", label: "系統藍圖", to: "/blueprint", icon: "blueprint" },
        ],
      },
    ];
  }
  const modules = ws.modules.filter((m) => m in MODULE_LABELS);
  const groups: NavGroup[] = [
    {
      title: "艦橋",
      code: "BRG",
      items: [
        { key: "overview", label: "工作總覽", to: "/overview", icon: "overview" },
        { key: "learning", label: "沉浸教學", to: "/learning", icon: "learning" },
        { key: "build", label: "快速上手", to: "/build", icon: "build" },
        { key: "capabilities", label: "功能地圖", to: "/capabilities", icon: "capabilities" },
        { key: "design", label: "主題圖庫", to: "/design", icon: "design" },
      ],
    },
    {
      title: "營運模組",
      code: "OPS",
      items: modules.map((m) => ({ key: `m-${m}`, label: MODULE_LABELS[m], to: `/m/${m}`, icon: m })),
    },
    {
      title: "後勤",
      code: "LOG",
      items: [
        { key: "administration", label: "行政工作台", to: "/administration", icon: "administration", testid: "office-nav" },
        { key: "reports", label: "模擬報表", to: "/reports", icon: "reports" },
        { key: "settings", label: "設定與資料", to: "/settings", icon: "settings" },
        // SP5：模擬模式多一個開發者頁（沙盒金鑰、webhook 與投遞紀錄）
        { key: "sandbox-developer", label: "開發者", to: "/sandbox/developer", icon: "developer" },
      ],
    },
  ];
  return groups.filter((g) => g.items.length > 0);
});

const guided = computed(() => Boolean(store.view?.workspace) && guide.active);

/** 引導首頁（工作總覽）放在步驟清單上方，不淡化。 */
const HOME_KEY = "overview";
/** 流程教學入口在引導期間不顯示（§5.2）。 */
const HIDDEN_WHILE_GUIDED = "learning";

const homeItem = computed(() => fullGroups.value.flatMap((g) => g.items).find((i) => i.key === HOME_KEY) ?? null);

const groups = computed<NavGroup[]>(() => {
  if (!guided.value) return fullGroups.value;
  const items = fullGroups.value
    .flatMap((g) => g.items)
    .filter((i) => i.key !== HOME_KEY && i.key !== HIDDEN_WHILE_GUIDED);
  return [{ title: "其他功能", code: "ETC", items, dim: true, testid: "guide-others" }];
});

/** 步驟依段落分組；段落名稱來自資料：第一段固定是開店設定，第二段是所選流程的標題。 */
const sections = computed(() => {
  const g = guide.guide;
  if (!guided.value || !g) return [];
  const flowTitle = g.available_flows.find((f) => f.id === g.flow)?.title ?? "業務流程";
  return (["setup", "flow"] as const)
    .map((stage) => ({
      stage,
      title: stage === "setup" ? "開店設定" : flowTitle,
      steps: g.steps.filter((s) => s.stage === stage),
    }))
    .filter((sec) => sec.steps.length > 0);
});

/**
 * 可收合分組的展開狀態：使用者點過就記在瀏覽器（`safeLocal` 內部以 try/catch 包住，
 * 無痕模式或儲存被停用時只在這次開啟期間有效），沒點過時依角色的預設。
 */
const OPEN_KEY = (key: string) => `erp-nav-open:${key}`;
const openState = ref<Record<string, boolean>>({});

function isOpen(group: NavGroup): boolean {
  const c = group.collapse;
  if (!c) return true;
  if (c.key in openState.value) return openState.value[c.key];
  const saved = safeLocal.get(OPEN_KEY(c.key));
  if (saved === "1") return true;
  if (saved === "0") return false;
  return c.defaultOpen;
}

function toggleGroup(group: NavGroup): void {
  const c = group.collapse;
  if (!c) return;
  const next = !isOpen(group);
  openState.value = { ...openState.value, [c.key]: next };
  safeLocal.set(OPEN_KEY(c.key), next ? "1" : "0");
}

function isActive(item: NavItem): boolean {
  return route.path === item.to;
}

function isCurrent(step: GuideStepView): boolean {
  return guide.guide?.current === step.id;
}

// 手機底部列可橫向捲動：目前步驟變動時捲到看得見的位置。
const stepsEl = ref<HTMLElement | null>(null);
watch(
  () => (guided.value ? guide.guide?.current : null),
  async (id) => {
    if (!id) return;
    await nextTick();
    const el = stepsEl.value?.querySelector<HTMLElement>("[aria-current=step]");
    el?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
  },
  { immediate: true },
);
</script>

<template>
  <nav class="rail" :class="{ 'rail--guided': guided }" aria-label="艦橋導覽">
    <div v-if="guided" class="rail__group rail__group--guide">
      <p class="rail__group-title">
        <span>新手引導</span>
        <span class="num rail__group-code" aria-hidden="true">GDE</span>
      </p>
      <ul v-if="homeItem" class="rail__list">
        <li>
          <RouterLink
            :to="homeItem.to"
            class="rail__link"
            :class="{ 'is-active': isActive(homeItem) }"
            :aria-current="isActive(homeItem) ? 'page' : undefined"
          >
            <svg class="rail__icon" viewBox="0 0 24 24" aria-hidden="true"><path :d="ICONS[homeItem.icon]" /></svg>
            <span class="rail__label">{{ homeItem.label }}</span>
          </RouterLink>
        </li>
      </ul>
      <div ref="stepsEl" class="rail__steps" data-testid="guide-steps">
        <template v-for="sec in sections" :key="sec.stage">
          <p class="rail__stage">{{ sec.title }}</p>
          <ol class="rail__list" :aria-label="sec.title">
            <li v-for="(step, i) in sec.steps" :key="step.id">
              <RouterLink
                :to="guide.stepPath(step)"
                class="rail__link rail__step"
                :class="{ 'is-done': step.done, 'is-current': isCurrent(step) }"
                :aria-current="isCurrent(step) ? 'step' : undefined"
              >
                <span class="rail__marker num" aria-hidden="true">
                  <svg v-if="step.done" class="rail__check" viewBox="0 0 24 24"><path :d="ICONS.check" /></svg>
                  <template v-else>{{ i + 1 }}</template>
                </span>
                <span v-if="step.done" class="sr-only" data-testid="guide-step-done">已完成：</span>
                <span class="rail__label rail__step-title" data-testid="guide-step-title">{{ step.title }}</span>
              </RouterLink>
            </li>
          </ol>
        </template>
      </div>
    </div>
    <div
      v-for="group in groups"
      :key="group.code"
      class="rail__group"
      :class="{ 'rail__group--dim': group.dim }"
      :data-testid="group.testid"
    >
      <button
        v-if="group.collapse"
        type="button"
        class="rail__group-title rail__group-toggle"
        :aria-expanded="isOpen(group)"
        :aria-controls="`rail-list-${group.code}`"
        :data-testid="group.testid ? `${group.testid}-toggle` : undefined"
        @click="toggleGroup(group)"
      >
        <span>{{ group.title }}</span>
        <span class="rail__group-end">
          <span class="num rail__group-code" aria-hidden="true">{{ group.code }}</span>
          <svg class="rail__chevron" :class="{ 'is-open': isOpen(group) }" viewBox="0 0 24 24" aria-hidden="true"><path :d="ICONS.chevron" /></svg>
        </span>
      </button>
      <p v-else class="rail__group-title">
        <span>{{ group.title }}</span>
        <span class="num rail__group-code" aria-hidden="true">{{ group.code }}</span>
      </p>
      <ul :id="`rail-list-${group.code}`" class="rail__list" :class="{ 'rail__list--collapsed': !isOpen(group) }">
        <li v-for="item in group.items" :key="item.key">
          <RouterLink
            :to="item.to"
            class="rail__link"
            :class="{ 'is-active': isActive(item) }"
            :aria-current="isActive(item) ? 'page' : undefined"
            :data-testid="item.testid"
          >
            <svg class="rail__icon" viewBox="0 0 24 24" aria-hidden="true"><path :d="ICONS[item.icon] ?? ICONS.overview" /></svg>
            <span class="rail__label">{{ item.label }}</span>
          </RouterLink>
        </li>
      </ul>
    </div>
    <p v-if="!auth.isProduction" class="rail__foot">每位訪客獨立 · 只保存模擬資料</p>
  </nav>
</template>

<style scoped>
.rail {
  display: flex;
  flex-direction: column;
  gap: calc(var(--gap) * 1.4);
  padding: var(--pad) calc(var(--pad) * 0.75);
  height: 100%;
  overflow-y: auto;
  background: linear-gradient(180deg, color-mix(in srgb, var(--surface) 92%, transparent), color-mix(in srgb, var(--bg-deep) 90%, transparent));
  border-right: 1px solid var(--line);
  box-shadow: inset -1px 0 0 color-mix(in srgb, var(--accent) 18%, transparent);
}
.rail__group-title {
  display: flex;
  justify-content: space-between;
  margin: 0 0 6px;
  padding: 0 8px;
  font-size: 0.85rem;
  letter-spacing: 0.2em;
  color: var(--ink-faint);
}
.rail__group-code {
  color: var(--accent);
  opacity: 0.7;
}
.rail__group-toggle {
  width: 100%;
  align-items: center;
  background: transparent;
  border: 0;
  border-radius: var(--radius-sm);
  font: inherit;
  font-size: 0.85rem;
  cursor: pointer;
  min-height: 32px;
}
.rail__group-toggle:hover,
.rail__group-toggle:focus-visible {
  color: var(--ink);
}
.rail__group-end {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.rail__chevron {
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-width: 2;
  transform: rotate(-90deg);
  transition: transform var(--motion-fast);
}
.rail__chevron.is-open {
  transform: none;
}
/* 收合只在桌面生效；手機底部列沒有分組標題，項目一律顯示 */
@media (min-width: 760px) {
  .rail__list--collapsed {
    display: none;
  }
}
.rail__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 2px;
}
.rail__link {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: var(--control-h);
  padding: 0 10px;
  color: var(--ink-dim);
  text-decoration: none;
  font-size: 1rem;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  transition:
    color var(--motion-fast),
    background var(--motion-fast);
}
.rail__link:hover {
  color: var(--ink);
  background: color-mix(in srgb, var(--accent) 8%, transparent);
}
.rail__link.is-active {
  color: var(--ink);
  background: linear-gradient(90deg, color-mix(in srgb, var(--accent) 22%, transparent), transparent);
  border-color: color-mix(in srgb, var(--accent) 35%, transparent);
}
.rail__link.is-active::before {
  content: "";
  position: absolute;
  left: -1px;
  top: 6px;
  bottom: 6px;
  width: 3px;
  background: var(--accent);
  box-shadow: 0 0 10px var(--accent);
}
.rail__icon {
  width: 18px;
  height: 18px;
  flex-shrink: 0;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.is-active .rail__icon {
  stroke: var(--accent);
  filter: drop-shadow(0 0 4px var(--glow));
}
.rail__foot {
  margin: auto 0 0;
  padding: 0 8px;
  font-size: 0.8rem;
  color: var(--ink-faint);
}

/* 新手引導：步驟清單 */
.rail__steps {
  display: grid;
  gap: 4px;
  margin-top: 4px;
}
.rail__stage {
  margin: 6px 0 2px;
  padding: 0 10px;
  font-size: 0.8rem;
  color: var(--ink-faint);
}
.rail__step {
  min-height: var(--control-h);
  padding-top: 4px;
  padding-bottom: 4px;
}
.rail__step-title {
  /* 窄桌面 + 特大字級（軌道約 295px）時標題換行，不撐開軌道 */
  min-width: 0;
  overflow-wrap: anywhere;
  line-height: 1.3;
}
.rail__marker {
  display: inline-grid;
  place-items: center;
  flex-shrink: 0;
  width: 1.4em;
  height: 1.4em;
  font-size: 0.8rem;
  border: 1px solid var(--line);
  border-radius: 50%;
  color: var(--ink-faint);
}
.rail__check {
  width: 0.95em;
  height: 0.95em;
  fill: none;
  stroke: currentColor;
  stroke-width: 2.4;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.rail__step.is-done {
  color: var(--ink-faint);
}
.rail__step.is-done .rail__marker {
  color: var(--accent);
  border-color: color-mix(in srgb, var(--accent) 45%, transparent);
}
.rail__step.is-current {
  color: var(--ink);
  background: linear-gradient(90deg, color-mix(in srgb, var(--accent) 22%, transparent), transparent);
  border-color: color-mix(in srgb, var(--accent) 35%, transparent);
}
.rail__step.is-current::before {
  content: "";
  position: absolute;
  left: -1px;
  top: 6px;
  bottom: 6px;
  width: 3px;
  background: var(--accent);
  box-shadow: 0 0 10px var(--accent);
}
.rail__step.is-current .rail__marker {
  color: var(--accent-ink);
  background: var(--accent);
  border-color: var(--accent);
  box-shadow: 0 0 8px var(--glow);
}
/* 其他功能：文字改用主題的淡色墨水（各主題自行保證對比），只淡化圖示；仍是可點擊的連結 */
.rail__group--dim .rail__link:not(.is-active) {
  color: var(--ink-dim);
}
.rail__group--dim .rail__link:not(.is-active) .rail__icon {
  opacity: 0.5;
}
.rail__group--dim .rail__link:hover,
.rail__group--dim .rail__link:focus-visible {
  color: var(--ink);
}
.rail__group--dim .rail__link:hover .rail__icon,
.rail__group--dim .rail__link:focus-visible .rail__icon {
  opacity: 1;
}

/* 手機寬度：底部列 */
@media (max-width: 759.98px) {
  .rail {
    flex-direction: row;
    gap: 0;
    padding: 0 4px;
    height: auto;
    overflow-x: auto;
    overflow-y: hidden;
    border-right: 0;
    border-top: 1px solid var(--line);
    box-shadow: 0 -8px 24px color-mix(in srgb, var(--bg-deep) 70%, transparent);
    background: color-mix(in srgb, var(--surface) 96%, transparent);
    backdrop-filter: blur(6px);
    scrollbar-width: none;
  }
  .rail__group {
    display: contents;
  }
  .rail__group-title,
  .rail__foot {
    display: none;
  }
  .rail__list {
    display: flex;
    gap: 0;
  }
  .rail__link {
    flex-direction: column;
    justify-content: center;
    gap: 2px;
    min-width: 68px;
    min-height: 58px;
    padding: 4px 6px;
    font-size: 0.75rem;
    border: 0;
    border-radius: 0;
  }
  .rail__label {
    white-space: nowrap;
  }
  .rail__link.is-active::before {
    left: 12px;
    right: 12px;
    top: -1px;
    bottom: auto;
    width: auto;
    height: 3px;
  }
  .rail__link.is-active {
    background: linear-gradient(180deg, color-mix(in srgb, var(--accent) 20%, transparent), transparent);
  }
  .rail__steps {
    display: contents;
  }
  .rail__stage {
    display: none;
  }
  .rail__step-title {
    max-width: 6.5em;
    overflow: hidden;
    text-overflow: ellipsis;
    overflow-wrap: normal;
  }
  .rail__step.is-current::before {
    left: 12px;
    right: 12px;
    top: -1px;
    bottom: auto;
    width: auto;
    height: 3px;
  }
  .rail__step.is-current {
    background: linear-gradient(180deg, color-mix(in srgb, var(--accent) 20%, transparent), transparent);
  }
}
</style>
