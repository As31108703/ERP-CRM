<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { AccReminder, GuideStepView } from "../../api/types";
import { downloadFile } from "../../lib/download";
import { type DashboardCard, dashboardCards, fetchDashboard } from "../accounting/production/components/ledgerApi";
import { fetchReminders } from "../accounting/production/components/bookkeeperApi";
import { inAppPath } from "../accounting/production/components/links";
import QuestionsPanel from "../accounting/production/QuestionsPanel.vue";
import EInvoiceHomeCard from "../einvoice/production/EInvoiceHomeCard.vue";
import { useAuthStore } from "../../stores/auth";
import { useGuideStore } from "../../stores/guide";
import { useWorkspaceStore } from "../../stores/workspace";
import { useGuidePath } from "../../ui/useGuidePath";
import PageHead from "../shared/PageHead.vue";
import { rolesText, usePermissions } from "./production";

/**
 * 正式模式的公司首頁：目前公司、我的角色，以及依權限列出的常用入口。
 * 新手引導中時在最上方列出步驟（連到各正式頁面，門市銷售步驟可下載範例檔）；第二段開始前選擇流程。
 * 換頁時由提示列（GuideBar）重新讀取引導狀態。
 * 開帳月過完還沒結算時，顯示月底成本結算的提示卡片（只是提示，不列入引導步驟）。
 * 公司啟用會計且有 `arap:read` 時，顯示老闆看板的摘要（每個數字一句後端寫好的話），可以點進看板。
 * 公司啟用電子發票時，顯示電子發票卡片（尚未開通連到設定精靈，啟用後是發票異常張數）。
 * 公司啟用會計時，待辦列出後端的提醒（例如營業稅截止前 10 天，何時提醒由後端決定）與記帳士的詢問（可以直接回覆）。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const guide = useGuideStore();
const stepPath = useGuidePath();
const { can } = usePermissions();

const guided = computed(() => (guide.guide?.mode === "guided" ? guide.guide : null));
const steps = computed<GuideStepView[]>(() => guided.value?.steps ?? []);
const flowTitle = computed(() => guided.value?.available_flows.find((f) => f.id === guided.value?.flow)?.title ?? "");
const costHint = computed(() => guide.guide?.cost_close_hint === true);

const sampleError = ref("");
async function downloadSample(url: string): Promise<void> {
  sampleError.value = (await downloadFile(url, "門市銷售範例.csv")) ?? "";
}

/* ── 待辦：後端的提醒與記帳士的詢問 ─────────────────────────── */
const hasAccounting = computed(() => store.companyView?.modules.includes("accounting") === true);
const reminders = shallowRef<AccReminder[]>([]);
onMounted(async () => {
  if (!hasAccounting.value) return;
  try {
    reminders.value = await fetchReminders();
  } catch {
    // 首頁只是摘要：讀不到就不顯示
    reminders.value = [];
  }
});

/* ── 老闆看板摘要 ─────────────────────────── */
const dashCards = shallowRef<DashboardCard[]>([]);
onMounted(async () => {
  if (!store.companyView?.modules.includes("accounting") || !can("arap:read")) return;
  try {
    dashCards.value = dashboardCards(await fetchDashboard());
  } catch {
    // 首頁只是摘要：讀不到就不顯示，看板頁會顯示錯誤原文
    dashCards.value = [];
  }
});

const company = computed(() => store.companyView?.company ?? null);
const roles = computed(() => rolesText(store.companyView));

interface Shortcut {
  to: string;
  title: string;
  text: string;
}

const shortcuts = computed<Shortcut[]>(() => {
  const out: Shortcut[] = [];
  if (store.companyView?.modules.includes("crm") && can("crm:read")) {
    out.push({ to: "/m/crm", title: "客戶管理", text: can("crm:write") ? "新增、修改客戶與聯絡人" : "查看客戶與聯絡人" });
  }
  if (can("migration:read")) out.push({ to: "/erp/migration", title: "從舊系統搬資料", text: "匯入舊系統的資料、核對後完成開帳" });
  if (can("company:read")) out.push({ to: "/company/members", title: "成員與權限", text: can("company:manage_members") ? "邀請同事、調整角色" : "看看誰在這家公司" });
  if (auth.isCloud && can("company:manage_engagements")) out.push({ to: "/company/engagements", title: "委任記帳", text: "邀請記帳事務所幫你記帳" });
  if (can("audit:read")) out.push({ to: "/company/audit", title: "操作紀錄", text: "誰在什麼時候改了什麼" });
  if (can("company:read")) out.push({ to: "/company", title: "公司資料", text: "名稱、統一編號與產業" });
  return out;
});
</script>

<template>
  <div class="ppage" data-testid="page-production-home">
    <PageHead
      code="HOME"
      :title="company ? company.name : '首頁'"
      :lead="`${auth.account?.display_name || '你好'}，你在這家公司的角色是${roles || '成員'}。`"
    />
    <section v-if="costHint" class="ppage__section home__hint" data-testid="cost-close-hint">
      <h2 class="ppage__section-title">月底到了，跟著步驟完成第一次成本結算</h2>
      <p class="ppage__lead">上個月的進貨、銷售與盤點都記好之後，結算一次就能算出每項商品的平均成本與毛利。</p>
      <p v-if="can('cost:read')"><RouterLink to="/erp/costing/close" class="btn btn--primary btn--sm" data-testid="cost-close-link">前往成本結算</RouterLink></p>
    </section>
    <section v-if="guided" class="ppage__section" data-testid="production-guide">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">新手引導{{ flowTitle ? `：${flowTitle}` : "" }}</h2>
        <button type="button" class="btn btn--ghost btn--sm" data-testid="guide-skip" :disabled="guide.busy" @click="guide.skip()">先略過，直接使用</button>
      </div>
      <ol class="ppage__list home__steps">
        <li v-for="step in steps" :key="`${step.stage}:${step.id}`" class="ppage__row" :data-testid="`guide-step-${step.id}`" :aria-current="guided.current === step.id ? 'step' : undefined">
          <div class="ppage__main">
            <span class="ppage__name">
              <span v-if="step.done" data-testid="guide-step-done">✓ </span>{{ step.title }}
            </span>
            <span class="ppage__meta">{{ step.body }}</span>
          </div>
          <span class="home__step-actions">
            <button v-if="step.sample" type="button" class="btn btn--ghost btn--sm" data-testid="guide-step-sample" @click="downloadSample(step.sample)">下載範例檔</button>
            <RouterLink v-if="step.id !== 'workspace'" :to="stepPath(step)" class="btn btn--sm" :class="guided.current === step.id ? 'btn--primary' : 'btn--ghost'" data-testid="guide-step-link">
              {{ step.done ? "查看" : "前往" }}
            </RouterLink>
          </span>
        </li>
      </ol>
      <p v-if="sampleError" class="ppage__error" role="alert">{{ sampleError }}</p>
      <div v-if="guided.stage === 'choose'" class="home__flows" data-testid="guide-flows">
        <p class="ppage__lead">開店設定完成了。選一條業務流程，跟著做一次：</p>
        <button v-for="f in guided.available_flows" :key="f.id" type="button" class="btn btn--primary btn--sm" :data-testid="`guide-flow-${f.id}`" :disabled="guide.busy" @click="guide.chooseFlow(f.id)">
          {{ f.title }}
        </button>
      </div>
      <p v-if="guide.error" class="ppage__error" role="alert">{{ guide.error }}</p>
    </section>
    <section v-if="reminders.length" class="ppage__section home__hint" data-testid="home-reminders">
      <h2 class="ppage__section-title">提醒</h2>
      <ul class="ppage__list">
        <li v-for="r in reminders" :key="r.code" class="ppage__row" :data-testid="`home-reminder-${r.code}`">
          <RouterLink v-if="inAppPath(r.to)" :to="inAppPath(r.to)!" class="ppage__name">{{ r.label }}</RouterLink>
          <span v-else class="ppage__name">{{ r.label }}</span>
        </li>
      </ul>
    </section>
    <EInvoiceHomeCard />
    <QuestionsPanel v-if="hasAccounting" />
    <section v-if="dashCards.length" class="ppage__section" data-testid="home-dashboard">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">老闆看板</h2>
        <RouterLink to="/erp/money/dashboard" class="btn btn--ghost btn--sm">看完整看板</RouterLink>
      </div>
      <ul class="ppage__list">
        <li v-for="c in dashCards" :key="c.key" class="ppage__row">
          <div class="ppage__main">
            <span class="ppage__name">{{ c.title }}<span v-if="c.tentative" class="ppage__meta">（暫估）</span></span>
            <span class="ppage__meta">{{ c.sentence }}</span>
          </div>
        </li>
      </ul>
    </section>
    <section class="ppage__section">
      <h2 class="ppage__section-title">常用功能</h2>
      <ul class="home__grid">
        <li v-for="s in shortcuts" :key="s.to">
          <RouterLink :to="s.to" class="home__card">
            <strong>{{ s.title }}</strong>
            <span class="ppage__meta">{{ s.text }}</span>
          </RouterLink>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.home__grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 220px), 1fr));
}
.home__card {
  display: grid;
  gap: 4px;
  height: 100%;
  padding: 14px 16px;
  color: var(--ink);
  text-decoration: none;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--bg-deep);
  transition: border-color var(--motion-fast);
}
.home__steps .ppage__row[aria-current="step"] {
  border-left: 3px solid var(--accent);
  padding-left: 8px;
}
.home__step-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.home__flows {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.home__flows .ppage__lead {
  flex-basis: 100%;
}
.home__hint {
  border-left: 3px solid var(--accent);
}
.home__card:hover,
.home__card:focus-visible {
  border-color: var(--accent);
}
</style>
