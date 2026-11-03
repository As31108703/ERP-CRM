import {
  createRouter,
  createWebHashHistory,
  type RouteLocationNormalized,
  type RouteLocationRaw,
  type RouterHistory,
  type RouteRecordRaw,
} from "vue-router";
import { onAuthRequired, onCompanyMissing } from "./api/client";
import { safeRedirect } from "./lib/redirect";
import { useAuthStore } from "./stores/auth";
import { usePreferencesStore } from "./stores/preferences";
import { MODULE_ROUTES } from "./lib/records";
import { useWorkspaceStore } from "./stores/workspace";

export { MODULE_ROUTES };

/** 沒有工作區時仍可進入的頁面，其他一律導向 /build。 */
export const SETUP_ROUTES = ["design", "custom", "capabilities", "blueprint", "build"] as const;

const Placeholder = () => import("./views/PlaceholderView.vue");
const DesignStudio = () => import("./modules/design/DesignStudio.vue");
const PAGES: Record<string, () => Promise<unknown>> = {
  design: DesignStudio,
  overview: () => import("./modules/overview/OverviewPage.vue"),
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
 * - `account`：需要登入，但不需要公司（帳號設定、建立公司）。
 * 這些頁面與 lib/linkToken 的信件連結路徑同名。
 */
export type AuthAccess = "guest" | "public" | "account";

export const AUTH_ROUTES = {
  login: "login",
  register: "register",
  verify: "verify",
  forgot: "forgot-password",
  reset: "reset-password",
  acceptInvite: "accept-invite",
  account: "account",
  /** 建立公司頁由 Task 10 提供元件；已登入但沒有公司時導向這裡。 */
  companyCreate: "company-create",
} as const;

const authRoutes: { path: string; name: string; title: string; auth: AuthAccess; component: () => Promise<unknown> }[] = [
  { path: "/login", name: AUTH_ROUTES.login, title: "登入", auth: "guest", component: () => import("./modules/auth/LoginPage.vue") },
  { path: "/register", name: AUTH_ROUTES.register, title: "註冊", auth: "guest", component: () => import("./modules/auth/RegisterPage.vue") },
  { path: "/forgot-password", name: AUTH_ROUTES.forgot, title: "忘記密碼", auth: "guest", component: () => import("./modules/auth/ForgotPage.vue") },
  { path: "/verify", name: AUTH_ROUTES.verify, title: "驗證信箱", auth: "public", component: () => import("./modules/auth/VerifyPage.vue") },
  { path: "/reset-password", name: AUTH_ROUTES.reset, title: "重設密碼", auth: "public", component: () => import("./modules/auth/ResetPage.vue") },
  { path: "/accept-invite", name: AUTH_ROUTES.acceptInvite, title: "接受邀請", auth: "public", component: () => import("./modules/auth/AcceptInvitePage.vue") },
  { path: "/account", name: AUTH_ROUTES.account, title: "帳號設定", auth: "account", component: () => import("./modules/auth/AccountSettingsPage.vue") },
  { path: "/company/new", name: AUTH_ROUTES.companyCreate, title: "建立公司", auth: "account", component: Placeholder },
];

export const routes: RouteRecordRaw[] = [
  { path: "/", redirect: "/overview" },
  ...authRoutes.map(({ path, name, title, auth, component }) => ({ path, name, component, meta: { title, auth } })),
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
    if (access === "guest" || access === "public") return;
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

  router.beforeEach(async (to) => {
    const auth = useAuthStore();
    await auth.ready().catch(() => undefined);
    const access = to.meta.auth as AuthAccess | undefined;
    if (auth.isProduction) return productionGuard(to, access);
    // 帳號頁只在正式模式存在
    if (access) return { path: "/overview" };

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
    if (access === "public") return true;
    // 登入狀態暫時無法確認（不是 401）：留在原路由，由 App 顯示說明與「重新讀取」
    if (auth.checkError) return true;
    if (access === "guest") return auth.isAuthenticated ? (safeRedirect(to.query.redirect) ?? "/") : true;
    if (!auth.isAuthenticated) return loginLocation(to);
    if (access === "account") return true;
    if (auth.companies.length === 0) return { name: AUTH_ROUTES.companyCreate };
    const store = useWorkspaceStore();
    await store.ready();
    return true;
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
