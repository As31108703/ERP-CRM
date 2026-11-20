import {
  createRouter,
  createWebHashHistory,
  type RouteLocationNormalized,
  type RouteComponent,
  type RouteLocationRaw,
  type RouterHistory,
  type RouteRecordRaw,
} from "vue-router";
import { getMode, onAuthRequired, onCompanyMissing, onReadOnlyRefused, onSupportEnded } from "./api/client";
import { safeRedirect } from "./lib/redirect";
import { SUPPORT_ROUTE } from "./lib/supportMode";
// 建立公司是新帳號登入後的第一頁，直接打包進主程式（登入後立即顯示，不必等延遲載入）
import CreateCompanyPage from "./modules/company/CreateCompanyPage.vue";
import { homePath } from "./modules/company/production";
import { useAuthStore } from "./stores/auth";
import { useLimitsStore } from "./stores/limits";
import { usePreferencesStore } from "./stores/preferences";
import { MODULE_ROUTES } from "./lib/records";
import { ERP_ROUTES } from "./modules/shared/production/routes";
import { useWorkspaceStore } from "./stores/workspace";

export { MODULE_ROUTES };

/** 沒有工作區時仍可進入的頁面，其他一律導向 /build。 */
export const SETUP_ROUTES = ["design", "custom", "capabilities", "blueprint", "build"] as const;

const Placeholder = () => import("./views/PlaceholderView.vue");
const ProductionHome = () => import("./modules/company/ProductionHomePage.vue");
const DesignStudio = () => import("./modules/design/DesignStudio.vue");
const PAGES: Record<string, () => Promise<unknown>> = {
  design: DesignStudio,
  // 正式模式的首頁另有元件（路由守衛已確定模式後才載入元件，同一個 router 只會載入其中一個）
  overview: () => (getMode() === "production" ? ProductionHome() : import("./modules/overview/OverviewPage.vue")),
  learning: () => import("./modules/learning/LearningStudio.vue"),
  build: () => import("./modules/build/BuildWizard.vue"),
  custom: () => import("./modules/build/CustomSetup.vue"),
  capabilities: () => import("./modules/capabilities/CapabilityMap.vue"),
  blueprint: () => import("./modules/blueprint/BlueprintPage.vue"),
  administration: () => import("./modules/administration/AdminDesk.vue"),
  reports: () => import("./modules/reports/ReportsPage.vue"),
  settings: () => import("./modules/settings/SettingsPage.vue"),
};

const named: { name: string; title: string }[] = [
  { name: "build", title: "快速上手" },
  { name: "custom", title: "自訂建置" },
  { name: "overview", title: "工作總覽" },
  { name: "learning", title: "沉浸教學" },
  { name: "design", title: "主題圖庫" },
  { name: "capabilities", title: "功能地圖" },
  { name: "blueprint", title: "系統藍圖" },
  { name: "administration", title: "行政工作台" },
  { name: "reports", title: "模擬報表" },
  { name: "settings", title: "設定與資料" },
];

/**
 * 正式模式的帳號頁（模擬模式不存在，前往時回到工作總覽）。`meta.auth`：
 * - `guest`：未登入才看得到（登入、註冊、忘記密碼），已登入時回到首頁；
 * - `public`：登入與否都可進入（信件連結：驗證信箱、重設密碼、接受邀請）；
 * - `account`：需要登入，但不需要公司（帳號設定、建立公司）；
 * - `support`：平台支援人員的入口（確認兌換入口權杖、支援檢視已結束的說明），登入與否都可進入。
 * 這些頁面與 lib/linkToken 的信件連結路徑同名。
 */
export type AuthAccess = "guest" | "public" | "account" | "support";

export const AUTH_ROUTES = {
  login: "login",
  register: "register",
  verify: "verify",
  forgot: "forgot-password",
  reset: "reset-password",
  acceptInvite: "accept-invite",
  account: "account",
  /** 已登入但沒有公司也沒有事務所時導向這裡。 */
  companyCreate: "company-create",
  firmCreate: "firm-create",
  firmHome: "firm-home",
  firmMembers: "firm-members",
  firmEngagements: "firm-engagements",
  acceptFirmInvite: "accept-firm-invite",
} as const;

/** 只在雲端正式模式存在的頁面（自架版沒有記帳事務所）。 */
const CLOUD_ONLY = new Set<string>([
  AUTH_ROUTES.firmCreate,
  AUTH_ROUTES.firmHome,
  AUTH_ROUTES.firmMembers,
  AUTH_ROUTES.firmEngagements,
  AUTH_ROUTES.acceptFirmInvite,
  "company-engagements",
  // SP6 Task 13：方案與帳單、支援授權只在雲端版（自架版的限制來自授權檔）
  "company-billing",
  "company-support",
  SUPPORT_ROUTE,
  // SP6 Task 23：條款與同意只在雲端版（自架版的條款隨授權檔）
  "legal",
]);

/** 只在自架版正式模式存在的頁面（SP6 Task 22：系統授權來自授權檔，雲端版沒有）。 */
const SELF_HOSTED_ONLY = new Set<string>(["company-license"]);

/** 模擬模式專用的頁面：正式模式前往時回到首頁。 */
const SIMULATION_ONLY = new Set<string>(["build", "custom", "learning", "capabilities", "blueprint", "administration", "reports", "settings", "sandbox-developer"]);

const DeveloperPage = () => import("./modules/developer/DeveloperPage.vue");
/**
 * 公開串接文件（`meta.docs`，R-23）：兩種模式都不需要登入、公司或工作區，每個守衛都直接放行，
 * App 也不套工作台外殼。後端錯誤的 `doc_url` 是 `/#/developers?error=<code>`。
 */
const docsRoute: RouteRecordRaw = {
  path: "/developers",
  name: "developers",
  component: () => import("./modules/developer/docs/DevelopersDocsPage.vue"),
  meta: { title: "串接文件", docs: true },
};
/** 模擬模式的開發者頁（沙盒）：與正式的 `/erp/developer` 同一個元件，照模擬模式既有的守衛（需要工作區）。 */
const sandboxDeveloperRoute: RouteRecordRaw = {
  path: "/sandbox/developer",
  name: "sandbox-developer",
  component: DeveloperPage,
  props: { mode: "sandbox" },
  meta: { title: "開發者" },
};
/** 正式模式開放的模組頁（其餘模組留到之後的子專案）。 */
const PRODUCTION_MODULES = new Set<string>(["crm"]);

const authRoutes: { path: string; name: string; title: string; auth: AuthAccess; component: RouteComponent | (() => Promise<unknown>) }[] = [
  { path: "/login", name: AUTH_ROUTES.login, title: "登入", auth: "guest", component: () => import("./modules/auth/LoginPage.vue") },
  { path: "/register", name: AUTH_ROUTES.register, title: "註冊", auth: "guest", component: () => import("./modules/auth/RegisterPage.vue") },
  { path: "/forgot-password", name: AUTH_ROUTES.forgot, title: "忘記密碼", auth: "guest", component: () => import("./modules/auth/ForgotPage.vue") },
  { path: "/verify", name: AUTH_ROUTES.verify, title: "驗證信箱", auth: "public", component: () => import("./modules/auth/VerifyPage.vue") },
  { path: "/reset-password", name: AUTH_ROUTES.reset, title: "重設密碼", auth: "public", component: () => import("./modules/auth/ResetPage.vue") },
  { path: "/accept-invite", name: AUTH_ROUTES.acceptInvite, title: "接受邀請", auth: "public", component: () => import("./modules/auth/AcceptInvitePage.vue") },
  { path: "/account", name: AUTH_ROUTES.account, title: "帳號設定", auth: "account", component: () => import("./modules/auth/AccountSettingsPage.vue") },
  { path: "/company/new", name: AUTH_ROUTES.companyCreate, title: "建立公司", auth: "account", component: CreateCompanyPage },
  { path: "/firm/new", name: AUTH_ROUTES.firmCreate, title: "建立記帳事務所", auth: "account", component: () => import("./modules/firm/CreateFirmPage.vue") },
  { path: "/firm/:firmId", name: AUTH_ROUTES.firmHome, title: "客戶清單", auth: "account", component: () => import("./modules/firm/ClientsHomePage.vue") },
  { path: "/firm/:firmId/members", name: AUTH_ROUTES.firmMembers, title: "事務所同仁", auth: "account", component: () => import("./modules/firm/FirmMembersPage.vue") },
  { path: "/firm/:firmId/engagements", name: AUTH_ROUTES.firmEngagements, title: "委任與邀請", auth: "account", component: () => import("./modules/firm/FirmEngagementsPage.vue") },
  { path: "/accept-firm-invite", name: AUTH_ROUTES.acceptFirmInvite, title: "加入事務所", auth: "public", component: () => import("./modules/firm/AcceptFirmInvitePage.vue") },
  { path: "/support", name: SUPPORT_ROUTE, title: "平台支援人員檢視", auth: "support", component: () => import("./modules/support/production/SupportEntryPage.vue") },
  // SP6 Task 23：條款公開頁（`/#/legal/terms`，preflight R-29）、我的邀請
  { path: "/legal/:kind", name: "legal", title: "條款", auth: "public", component: () => import("./modules/legal/LegalPage.vue") },
  { path: "/account/invitations", name: "account-invitations", title: "我的邀請", auth: "account", component: () => import("./modules/auth/InvitationsInboxPage.vue") },
];

/** 正式模式公司範圍內的頁面：`permission` 是進入這一頁需要的權限（view 的 permissions）。 */
const companyRoutes: { path: string; name: string; title: string; permission: string; component: () => Promise<unknown> }[] = [
  { path: "/company", name: "company-profile", title: "公司資料", permission: "company:read", component: () => import("./modules/company/CompanyProfilePage.vue") },
  { path: "/company/members", name: "company-members", title: "成員與權限", permission: "company:read", component: () => import("./modules/company/MembersPage.vue") },
  { path: "/company/engagements", name: "company-engagements", title: "委任記帳", permission: "company:manage_engagements", component: () => import("./modules/company/EngagementsPage.vue") },
  { path: "/company/audit", name: "company-audit", title: "操作紀錄", permission: "audit:read", component: () => import("./modules/company/AuditPage.vue") },
  // SP6 Task 13：方案與帳單（含停止訂閱與完整資料匯出包）、支援授權（雲端版）；自架版的匯出包另有一頁
  { path: "/company/billing", name: "company-billing", title: "方案與帳單", permission: "billing:manage", component: () => import("./modules/billing/production/BillingPage.vue") },
  { path: "/company/support", name: "company-support", title: "支援授權", permission: "support:grant", component: () => import("./modules/support/production/SupportGrantsPage.vue") },
  { path: "/company/export", name: "company-export", title: "完整資料匯出包", permission: "company:export", component: () => import("./modules/billing/production/ExportPage.vue") },
  // SP6 Task 22：系統授權與診斷包（自架版、只有老闆）、個資請求（老闆與會計）
  { path: "/company/license", name: "company-license", title: "系統授權", permission: "license:manage", component: () => import("./modules/license/production/LicensePage.vue") },
  { path: "/company/privacy", name: "company-privacy", title: "個資請求", permission: "privacy:manage", component: () => import("./modules/privacy/production/PrivacyRequestsPage.vue") },
];

export const routes: RouteRecordRaw[] = [
  { path: "/", redirect: "/overview" },
  ...authRoutes.map(({ path, name, title, auth, component }) => ({ path, name, component, meta: { title, auth } })),
  ...companyRoutes.map(({ path, name, title, permission, component }) => ({
    path,
    name,
    component,
    meta: { title, production: true, permission },
  })),
  ...ERP_ROUTES.map(({ path, name, title, permission, module, component, props, alsoRequires }) => ({
    path,
    name,
    component,
    ...(props ? { props } : {}),
    meta: { title, production: true, permission, module, alsoRequires },
  })),
  docsRoute,
  sandboxDeveloperRoute,
  ...named.map(({ name, title }) => ({
    path: `/${name}`,
    name,
    component: PAGES[name] ?? Placeholder,
    meta: { title },
  })),
  {
    path: `/m/:module(${MODULE_ROUTES.join("|")})`,
    name: "module",
    component: () => import("./views/ModuleView.vue"),
    meta: { title: "模組" },
  },
  { path: "/:rest(.*)*", redirect: "/overview" },
];

export function createAppRouter(history: RouterHistory = createWebHashHistory()) {
  const router = createRouter({ history, routes });

  // 任何請求回 401 auth_required（工作階段過期、被作廢、再次驗證錯太多次）：回到登入頁
  onAuthRequired(() => {
    const auth = useAuthStore();
    // 還沒登入（例如守衛正在確認登入狀態）時由守衛決定去處；只有原本已登入、或健康檢查讀不到
    // 而暫時當成模擬模式時才需要在這裡導向登入頁。expire() 會一併丟掉公司資料與未確認的寫入。
    const relevant = auth.isAuthenticated || !auth.isProduction;
    auth.expire();
    if (!relevant) return;
    const current = router.currentRoute.value;
    const access = current.meta.auth as AuthAccess | undefined;
    if (access === "guest" || access === "public" || current.meta.docs) return;
    void router.replace(loginLocation(current));
  });

  // 404 company_missing（被移出公司、公司已封存）：重新讀取公司清單（這家公司會消失，改用剩下的第一家），
  // 丟掉這家公司的資料後重新導覽；一家都不剩時前往建立公司頁。
  let recovering = false;
  onCompanyMissing((_err, missingId) => {
    if (recovering) return;
    recovering = true;
    void (async () => {
      try {
        const auth = useAuthStore();
        const payload = await auth.me().catch(() => null);
        if (!payload) return;
        // 記帳士失去客戶公司的存取權（委任結束、被取消指派）：
        // 有自己的公司就切換過去（後端一起改記，重新整理不會再遇到同一個錯誤）；
        // 沒有的話離開這家公司並記下來，回到客戶清單
        if (missingId !== null && auth.activeCompanyId === missingId && !auth.companies.some((c) => c.id === missingId)) {
          const own = auth.companies[0];
          let switched = false;
          if (own) {
            switched = await auth
              .switchCompany(own.id)
              .then(() => true)
              .catch(() => false);
          }
          if (switched) {
            useWorkspaceStore().reset();
            await router.replace({ path: "/overview", force: true });
          } else {
            auth.leaveCompany(true);
            await router.replace(homePath());
          }
          return;
        }
        // 後端仍把這家公司列為目前公司時不重試，避免來回導覽；錯誤訊息留在畫面上
        if (auth.activeCompanyId === missingId && missingId !== null) return;
        useWorkspaceStore().reset();
        const current = router.currentRoute.value;
        if (auth.companies.length === 0 && auth.firms.length === 0) {
          await router.replace({ name: AUTH_ROUTES.companyCreate });
        } else {
          await router.replace({ path: current.path, query: current.query, hash: current.hash, force: true });
        }
      } finally {
        recovering = false;
      }
    })();
  });

  // 支援讀取回 404 support_grant_missing（授權到期、被撤銷或閒置太久）：離開支援模式並說明
  onSupportEnded(() => {
    const auth = useAuthStore();
    if (!auth.isSupport) return;
    auth.supportExpired();
    void router.replace({ name: SUPPORT_ROUTE });
  });

  // 寫入回 403 read_only（例如試用剛好到期）：重讀唯讀狀態，色帶與按鈕立刻反映
  onReadOnlyRefused(() => {
    void useLimitsStore().load();
  });

  router.beforeEach(async (to) => {
    // 公開串接文件：不看模式、登入、公司或工作區
    if (to.meta.docs) return true;
    const auth = useAuthStore();
    await auth.ready().catch(() => undefined);
    const access = to.meta.auth as AuthAccess | undefined;
    if (auth.isProduction) return productionGuard(to, access);
    // 帳號頁與公司頁只在正式模式存在
    if (access || to.meta.production) return { path: "/overview" };

    const store = useWorkspaceStore();
    await store.ready();
    // 讀取失敗時狀態未知：留在原路由，由 App 顯示錯誤與重試；重試成功後 App 會重跑這個守衛。
    if (store.loadFailed) return true;
    const name = typeof to.name === "string" ? to.name : "";
    if (!store.hasWorkspace) {
      if (!(SETUP_ROUTES as readonly string[]).includes(name)) return { path: "/build" };
    } else if (name === "custom") {
      return { path: "/overview" };
    }
    return true;
  });

  /**
   * 正式模式：未登入導向登入頁（記住原本要去的頁面）；已登入但沒有公司時導向建立公司頁；
   * 有公司時讀取這家公司的 view。模擬模式的「沒有工作區就去 /build」規則不適用。
   */
  async function productionGuard(to: RouteLocationNormalized, access: AuthAccess | undefined) {
    const auth = useAuthStore();
    const name = typeof to.name === "string" ? to.name : "";
    // 自架版沒有記帳事務所
    if (CLOUD_ONLY.has(name) && !auth.isCloud && auth.deployment !== null) return { path: "/" };
    if (SELF_HOSTED_ONLY.has(name) && auth.deployment !== null && auth.deployment !== "self_hosted") return { path: "/" };
    if (access === "public" || access === "support") return true;
    // 登入狀態暫時無法確認（不是 401）：留在原路由，由 App 顯示說明與「重新讀取」
    if (auth.checkError) return true;
    if (auth.isSupport) {
      // 平台支援人員只看這家公司的頁面；帳號頁（登入、帳號設定、建立公司）一律回到首頁
      if (access) return { path: "/overview" };
    } else {
      if (access === "guest") return auth.isAuthenticated ? (safeRedirect(to.query.redirect) ?? "/") : true;
      if (!auth.isAuthenticated) return loginLocation(to);
      if (access === "account") return true;
      // 沒有公司也沒有事務所：先建立公司（只有事務所的帳號以客戶清單為首頁）
      if (auth.companies.length === 0 && auth.firms.length === 0) return { name: AUTH_ROUTES.companyCreate };
    }
    // 記帳士的首頁是客戶清單；還沒進入任何公司時，公司範圍的頁面也回到客戶清單
    const home = homePath();
    if (name === "overview" && home !== "/overview") return home;
    if (!auth.activeCompanyId) return home;
    const store = useWorkspaceStore();
    await store.ready();
    // 讀取失敗時留在原路由，由 App 顯示錯誤與重試
    if (store.loadFailed) return true;
    if (SIMULATION_ONLY.has(name)) return { path: "/overview" };
    if (name === "module" && !productionModuleOpen(String(to.params.module ?? ""))) return { path: "/overview" };
    const needModule = to.meta.module;
    if (typeof needModule === "string" && !(store.companyView?.modules ?? []).includes(needModule)) return { path: "/overview" };
    const permission = to.meta.permission;
    if (typeof permission === "string" && !(store.companyView?.permissions ?? []).includes(permission)) return { path: "/overview" };
    const also = to.meta.alsoRequires;
    if (Array.isArray(also) && !also.every((p) => (store.companyView?.permissions ?? []).includes(String(p)))) return { path: "/overview" };
    return true;
  }

  /** 正式模式的模組頁：已上線、公司有啟用，且有讀取權限。 */
  function productionModuleOpen(module: string): boolean {
    const view = useWorkspaceStore().companyView;
    if (!PRODUCTION_MODULES.has(module) || !view?.modules.includes(module)) return false;
    return view.permissions.includes(`${module}:read`);
  }

  // 前往主題圖庫以外的頁面即取消外觀試看（「到工作台看效果」那一次除外）。
  router.afterEach((to, _from, failure) => {
    if (failure) return;
    usePreferencesStore().navigated(typeof to.name === "string" ? to.name : "");
  });

  return router;
}

function loginLocation(from: RouteLocationNormalized): RouteLocationRaw {
  const redirect = from.fullPath && from.fullPath !== "/" && from.name !== AUTH_ROUTES.login ? from.fullPath : undefined;
  return { name: AUTH_ROUTES.login, query: redirect ? { redirect } : {} };
}
