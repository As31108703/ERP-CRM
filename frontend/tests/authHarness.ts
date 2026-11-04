import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { vi, type Mock } from "vitest";
import { createMemoryHistory } from "vue-router";
import App from "../src/App.vue";
import { setCompanyId, setMode, setSession, setSessionId } from "../src/api/client";
import { createAppRouter } from "../src/router";
import { json } from "./overviewHarness";
// 先載入延遲載入的帳號頁，路由切換時不必等模組轉譯
import "../src/modules/auth/AcceptInvitePage.vue";
import "../src/modules/auth/AccountSettingsPage.vue";
import "../src/modules/auth/ForgotPage.vue";
import "../src/modules/auth/LoginPage.vue";
import "../src/modules/auth/RegisterPage.vue";
import "../src/modules/auth/ResetPage.vue";
import "../src/modules/auth/VerifyPage.vue";
import "../src/views/PlaceholderView.vue";

export const C1 = "11111111-1111-4111-8111-111111111111";
export const C2 = "22222222-2222-4222-8222-222222222222";

export const PROD_HEALTH = {
  name: "erpcrm",
  version: "0.1.0",
  simulation: false,
  real_finance: false,
  currency: "TWD",
  mode: "production",
  deployment: "cloud",
};

export function account(over: Record<string, unknown> = {}) {
  return {
    id: "a1",
    email: "boss@example.com",
    display_name: "王小明",
    email_verified: true,
    totp_enabled: false,
    ...over,
  };
}

export function session(over: Record<string, unknown> = {}) {
  return {
    account: account(),
    csrf: "csrf-1",
    companies: [
      { id: C1, name: "好客商行", tax_id: "04595257", roles: ["owner"] },
      { id: C2, name: "第二間公司", tax_id: "12345675", roles: ["sales"] },
    ],
    firms: [],
    active_company_id: C1,
    ...over,
  };
}

export function prodView(companyId = C1, csrf = "csrf-view") {
  return {
    mode: "production",
    company: { id: companyId, name: companyId === C1 ? "好客商行" : "第二間公司", tax_id: "04595257", industry: "retail" },
    roles: ["owner"],
    permissions: ["company:read"],
    modules: ["crm"],
    guide: null,
    csrf,
  };
}

export type Handler = (url: string, init: RequestInit) => Response | Promise<Response> | undefined;

/** 依網址回應；`routes` 沒有處理的網址一律 404 not_found。回傳 fetch 的 mock 以便檢查請求。 */
export function stubApi(routes: Record<string, Handler | unknown>): Mock {
  const fn = vi.fn(async (url: string, init: RequestInit = {}) => {
    const key = `${(init.method ?? "GET").toUpperCase()} ${url}`;
    const entry = key in routes ? routes[key] : routes[url];
    if (entry === undefined) return json(404, { error: { code: "not_found", message: "找不到資源" } });
    if (typeof entry === "function") {
      const res = await (entry as Handler)(url, init);
      if (res) return res;
      return json(404, { error: { code: "not_found", message: "找不到資源" } });
    }
    return json(200, entry);
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

export function header(call: unknown[], name: string): string | null {
  const init = (call[1] ?? {}) as RequestInit;
  return new Headers(init.headers).get(name);
}

export function bodyOf(call: unknown[]): Record<string, unknown> {
  const init = (call[1] ?? {}) as RequestInit;
  return JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
}

export function callsTo(fn: Mock, url: string, method = "POST"): unknown[][] {
  return fn.mock.calls.filter((c) => c[0] === url && ((c[1] as RequestInit | undefined)?.method ?? "GET") === method);
}

/** 每個測試開始前重設 pinia 與 api client 的模組層級狀態。 */
export function resetClient(): void {
  setActivePinia(createPinia());
  setMode("simulation");
  setCompanyId(null);
  setSessionId(null);
  setSession({ csrf: "", version: 0 });
  window.sessionStorage.clear();
}

export async function mountApp(path: string) {
  const router = createAppRouter(createMemoryHistory());
  const wrapper = mount(App, { global: { plugins: [router] }, attachTo: document.body });
  await router.push(path);
  await settle();
  return { wrapper, router };
}

/** 等路由守衛、延遲載入的元件與後續請求都完成。 */
export async function settle(): Promise<void> {
  for (let i = 0; i < 4; i++) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 0));
  }
}
