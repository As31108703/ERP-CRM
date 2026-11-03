import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { get, mutate } from "../src/api/client";
import { useAuthStore } from "../src/stores/auth";
import { useWorkspaceStore } from "../src/stores/workspace";
import {
  bodyOf,
  C1,
  C2,
  callsTo,
  header,
  mountApp,
  PROD_HEALTH,
  prodView,
  resetClient,
  settle,
  session,
  stubApi,
} from "./authHarness";
import { json } from "./overviewHarness";
import { workspace } from "./pageHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("mode switch", () => {
  it("health without mode is simulation", async () => {
    const fetchMock = stubApi({
      "/api/health": { name: "erpcrm", version: "0.1.0", simulation: true, real_finance: false, currency: "SIM" },
      "/api/v1/workspace/view": { workspace: workspace(), csrf: "c", version: 7, report: null },
      "POST /api/v1/wallets": { result: "w1", version: 8 },
    });
    const { wrapper, router } = await mountApp("/overview");
    const auth = useAuthStore();
    expect(auth.mode).toBe("simulation");
    expect(auth.isProduction).toBe(false);
    expect(router.currentRoute.value.path).toBe("/overview");
    // 既有畫面照常：SIM 標籤、工作區名稱與版本號；不查詢登入狀態
    expect(wrapper.find(".cbar__sim").exists()).toBe(true);
    expect(wrapper.text()).toContain("星軌示範商店");
    expect(wrapper.text()).toContain("REV 0007");
    expect(wrapper.find("[data-testid=env-production]").exists()).toBe(false);
    expect(callsTo(fetchMock, "/api/v1/auth/me", "GET")).toHaveLength(0);

    // 帳號頁在模擬模式不存在
    await router.push("/login");
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");

    // 寫入仍帶 If-Match-Version，不帶公司與紀錄版本
    await mutate("POST", "/api/v1/wallets", { name: "A" }, { recordVersion: 3 });
    const [post] = callsTo(fetchMock, "/api/v1/wallets");
    expect(header(post, "If-Match-Version")).toBe("7");
    expect(header(post, "X-Company-Id")).toBeNull();
    expect(header(post, "If-Match-Record")).toBeNull();
    expect(header(post, "x-csrf-token")).toBe("c");
  });

  it("health that fails is treated as simulation", async () => {
    stubApi({
      "/api/health": () => json(500, { error: { code: "internal_error", message: "伺服器錯誤" } }),
      "/api/v1/workspace/view": { workspace: workspace(), csrf: "c", version: 7, report: null },
    });
    const { router } = await mountApp("/overview");
    expect(useAuthStore().mode).toBe("simulation");
    expect(router.currentRoute.value.path).toBe("/overview");
  });

  it("production sends company header and record version", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/crm/records": { items: [] },
      "PATCH /api/v1/crm/records/r1": { result: "r1", version: 4 },
      "POST /api/v1/crm/records": { result: "r2", version: 5 },
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["sales"] },
    });
    const auth = useAuthStore();
    await auth.ready();
    expect(auth.mode).toBe("production");
    expect(auth.activeCompanyId).toBe(C1);

    await get("/api/v1/crm/records");
    expect(header(callsTo(fetchMock, "/api/v1/crm/records", "GET")[0], "X-Company-Id")).toBe(C1);

    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 });
    const [patch] = callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH");
    expect(header(patch, "X-Company-Id")).toBe(C1);
    expect(header(patch, "If-Match-Record")).toBe("3");
    expect(header(patch, "If-Match-Version")).toBeNull();
    expect(header(patch, "x-csrf-token")).toBe("csrf-1");
    expect(header(patch, "Idempotency-Key")).toMatch(/^[A-Za-z0-9_-]{8,100}$/);

    // 建立新紀錄不帶 If-Match-Record
    await mutate("POST", "/api/v1/crm/records", { name: "乙" });
    const [create] = callsTo(fetchMock, "/api/v1/crm/records", "POST");
    expect(header(create, "If-Match-Record")).toBeNull();
    expect(header(create, "If-Match-Version")).toBeNull();

    // 切換公司：之後的請求帶新的公司與輪換後的 csrf
    await auth.switchCompany(C2);
    const [sw] = callsTo(fetchMock, "/api/v1/company/switch");
    expect(bodyOf(sw)).toEqual({ company_id: C2 });
    expect(header(sw, "X-Company-Id")).toBeNull();
    expect(auth.activeCompanyId).toBe(C2);
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "丙" }, { recordVersion: 4 });
    const second = callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH")[1];
    expect(header(second, "X-Company-Id")).toBe(C2);
    expect(header(second, "x-csrf-token")).toBe("csrf-2");
  });

  it("production pending retry keeps the original company and record version", async () => {
    let fail = true;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["sales"] },
      "PATCH /api/v1/crm/records/r1": () =>
        fail ? json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }) : json(200, { result: "r1", version: 9 }),
    });
    const auth = useAuthStore();
    await auth.ready();
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    await auth.switchCompany(C2);
    fail = false;
    const { retryPending } = await import("../src/api/client");
    await retryPending();
    const [first, again] = callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH");
    expect(header(again, "Idempotency-Key")).toBe(header(first, "Idempotency-Key"));
    expect(header(again, "X-Company-Id")).toBe(C1);
    expect(header(again, "If-Match-Record")).toBe("3");
    expect(header(again, "x-csrf-token")).toBe("csrf-2");
  });

  it("production unauthenticated redirects to login", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
    });
    const { wrapper, router } = await mountApp("/overview");
    expect(router.currentRoute.value.name).toBe("login");
    expect(router.currentRoute.value.query.redirect).toBe("/overview");
    expect(wrapper.find("[data-testid=page-login]").exists()).toBe(true);
    // 未登入時不讀公司資料
    expect(callsTo(fetchMock, "/api/v1/workspace/view", "GET")).toHaveLength(0);
    // 帳號設定也需要登入
    await router.push("/account");
    await settle();
    expect(router.currentRoute.value.name).toBe("login");
    // 信件連結頁登入與否都能進入
    await router.push("/verify");
    await settle();
    expect(router.currentRoute.value.name).toBe("verify");
  });

  it("logged in without a company goes to the create-company page", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ companies: [], active_company_id: null }),
    });
    const { router } = await mountApp("/overview");
    expect(router.currentRoute.value.name).toBe("company-create");
    await router.push("/account");
    await settle();
    expect(router.currentRoute.value.name).toBe("account");
    // 已登入時不再顯示登入頁
    await router.push("/login");
    await settle();
    expect(router.currentRoute.value.name).not.toBe("login");
  });

  it("auth_required on any request sends the user back to login", async () => {
    let expired = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": () =>
        expired ? json(401, { error: { code: "auth_required", message: "請先登入" } }) : json(200, prodView()),
    });
    const { wrapper, router } = await mountApp("/account");
    expect(router.currentRoute.value.name).toBe("account");
    expired = true;
    await useWorkspaceStore().refresh();
    await settle();
    expect(router.currentRoute.value.name).toBe("login");
    expect(router.currentRoute.value.query.redirect).toBe("/account");
    expect(useAuthStore().isAuthenticated).toBe(false);
    expect(wrapper.get("[data-testid=login-expired]").text()).toContain("登入已失效");
  });

  it("production badge visible", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": prodView(),
    });
    const { wrapper } = await mountApp("/account");
    const badge = wrapper.get("[data-testid=env-production]");
    expect(badge.text()).toBe("正式環境");
    expect(wrapper.find("[data-testid=env-band]").exists()).toBe(true);
    expect(wrapper.find(".cbar__sim").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("REV ");
    expect(wrapper.get("[data-testid=account-link]").text()).toContain("王小明");
    expect(document.title).toContain("正式環境");
  });

  it("production view supplies the csrf and does not block writes", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": prodView(C1, "csrf-from-view"),
    });
    const { router } = await mountApp("/overview");
    const store = useWorkspaceStore();
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(store.companyView?.company.name).toBe("好客商行");
    expect(store.loadFailed).toBe(false);
    expect(store.blockedReason()).toBeNull();
    const { getSession } = await import("../src/api/client");
    expect(getSession().csrf).toBe("csrf-from-view");
  });

  it("company errors are explained in plain words", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": () => json(404, { error: { code: "company_missing", message: "找不到公司" } }),
    });
    const { wrapper } = await mountApp("/overview");
    const panel = wrapper.get("[data-testid=load-failed]");
    expect(panel.text()).toContain("無法取得公司資料");
    expect(panel.text()).toContain("你已經不是這家公司的成員");
  });
});
