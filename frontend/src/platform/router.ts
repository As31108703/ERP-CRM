import { createRouter, createWebHistory, type RouteLocationRaw, type RouterHistory } from "vue-router";
import AcceptInvitePage from "./pages/AcceptInvitePage.vue";
import BillsPage from "./pages/BillsPage.vue";
import CompaniesPage from "./pages/CompaniesPage.vue";
import CompanyDetailPage from "./pages/CompanyDetailPage.vue";
import HealthPage from "./pages/HealthPage.vue";
import LoginPage from "./pages/LoginPage.vue";
import OperatorsPage from "./pages/OperatorsPage.vue";
import PlansPage from "./pages/PlansPage.vue";
import SupportPage from "./pages/SupportPage.vue";
// 子專案 6 Task 23：個資事故、條款發布、統一編號申請
import IncidentDetailPage from "./pages/IncidentDetailPage.vue";
import IncidentsPage from "./pages/IncidentsPage.vue";
import LegalDocsPage from "./pages/LegalDocsPage.vue";
import TaxIdClaimsPage from "./pages/TaxIdClaimsPage.vue";
import { CAP, can, fetchMe, onAuthLost, operator, reauthRequest, setOperator } from "./platformApi";

/**
 * 平台管理後台的路由（網址前綴 `/platform/`，nginx 與開發伺服器都送 platform.html）。
 * 登入頁與接受邀請頁不需要登入；其他頁第一次進入時以 `GET /me` 取回營運人員，沒有工作階段就到登入頁。
 * 每一頁依後端給的能力（`capabilities`）開放；沒有能力的頁面導回首頁（第一個可以使用的頁面）。
 * T23 在這裡追加路由。
 */

/** 導覽列（依能力顯示），順序也是首頁的優先順序。 */
export const NAV: { name: string; label: string; capability: string }[] = [
  { name: "companies", label: "公司", capability: CAP.companiesRead },
  { name: "bills", label: "帳單", capability: CAP.billsManage },
  { name: "plans", label: "方案設定", capability: CAP.plansManage },
  { name: "operators", label: "營運人員", capability: CAP.operatorsManage },
  { name: "health", label: "平台健康", capability: CAP.healthRead },
  { name: "support", label: "支援", capability: CAP.supportView },
  // 子專案 6 Task 23
  { name: "incidents", label: "個資事故", capability: CAP.incidentsManage },
  { name: "legal", label: "條款發布", capability: CAP.legalManage },
  { name: "tax-id-claims", label: "統一編號申請", capability: CAP.taxIdClaimsManage },
];

export function homeRoute(): RouteLocationRaw {
  const first = NAV.find((n) => can(n.capability));
  return { name: first?.name ?? "companies" };
}

export const PLATFORM_BASE_PATH = "/platform/";

export function createPlatformRouter(history: RouterHistory = createWebHistory(PLATFORM_BASE_PATH)) {
  const router = createRouter({
    history,
    routes: [
      { path: "/login", name: "login", component: LoginPage, meta: { public: true, title: "登入" } },
      { path: "/accept-invite", name: "accept-invite", component: AcceptInvitePage, meta: { public: true, title: "接受邀請" } },
      { path: "/", name: "home", component: CompaniesPage },
      { path: "/companies", name: "companies", component: CompaniesPage, meta: { capability: CAP.companiesRead, title: "公司" } },
      { path: "/companies/:id", name: "company", component: CompanyDetailPage, props: true, meta: { capability: CAP.companiesRead, title: "公司詳情" } },
      { path: "/bills", name: "bills", component: BillsPage, meta: { capability: CAP.billsManage, title: "帳單" } },
      { path: "/plans", name: "plans", component: PlansPage, meta: { capability: CAP.plansManage, title: "方案設定" } },
      { path: "/operators", name: "operators", component: OperatorsPage, meta: { capability: CAP.operatorsManage, title: "營運人員" } },
      { path: "/health", name: "health", component: HealthPage, meta: { capability: CAP.healthRead, title: "平台健康" } },
      { path: "/support", name: "support", component: SupportPage, meta: { capability: CAP.supportView, title: "支援" } },
      // 子專案 6 Task 23
      { path: "/incidents", name: "incidents", component: IncidentsPage, meta: { capability: CAP.incidentsManage, title: "個資事故" } },
      { path: "/incidents/:id", name: "incident", component: IncidentDetailPage, props: true, meta: { capability: CAP.incidentsManage, title: "事故明細" } },
      { path: "/legal", name: "legal", component: LegalDocsPage, meta: { capability: CAP.legalManage, title: "條款發布" } },
      { path: "/tax-id-claims", name: "tax-id-claims", component: TaxIdClaimsPage, meta: { capability: CAP.taxIdClaimsManage, title: "統一編號申請" } },
      { path: "/:pathMatch(.*)*", redirect: { name: "home" } },
    ],
  });

  router.beforeEach(async (to) => {
    // meta：public（不需要登入）、capability（需要的能力）、title（分頁標題）
    if (to.meta.public === true) return true;
    if (!operator.value) {
      try {
        await fetchMe();
      } catch {
        // 沒有工作階段（或連不上）：到登入頁；連線問題由登入頁送出時再說明
        return { name: "login" };
      }
    }
    if (to.name === "home") return homeRoute();
    const capability = to.meta.capability;
    if (typeof capability === "string" && !can(capability)) return homeRoute();
    return true;
  });

  router.afterEach((to) => {
    const title = typeof to.meta.title === "string" ? to.meta.title : "";
    document.title = title ? `${title}｜星軌平台管理` : "星軌平台管理";
  });

  // 工作階段失效（閒置太久、被停用、在別的分頁登出）：清掉營運人員並回到登入頁
  onAuthLost(() => {
    reauthRequest.value?.resolve(false);
    setOperator(null);
    void router.replace({ name: "login", query: { expired: "1" } });
  });

  return router;
}
