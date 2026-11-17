import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, get, getCompanyId, getSession, mutate, onAuthRequired, retryPending, setCsrf } from "../src/api/client";
import { readPending, savePending } from "../src/api/pending";
import { useAuthStore } from "../src/stores/auth";
import { useWorkspaceStore } from "../src/stores/workspace";
import {
  account,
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
import { hold } from "./quiet";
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
      "PATCH /api/v1/crm/records/r1": () =>
        fail ? json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }) : json(200, { result: "r1", version: 9 }),
    });
    const auth = useAuthStore();
    await auth.ready();
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    expect(readPending()).toMatchObject({ accountId: "a1", companyId: C1, recordVersion: 3 });
    // 同一個帳號、同一家公司（例如重新整理頁面後）可以重送；csrf 用目前的
    setCsrf("csrf-now");
    fail = false;
    await retryPending();
    const [first, again] = callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH");
    expect(header(again, "Idempotency-Key")).toBe(header(first, "Idempotency-Key"));
    expect(header(again, "X-Company-Id")).toBe(C1);
    expect(header(again, "If-Match-Record")).toBe("3");
    expect(header(again, "x-csrf-token")).toBe("csrf-now");
  });

  it("switching company drops the pending write instead of replaying it", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["sales"] },
      "PATCH /api/v1/crm/records/r1": () => json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }),
    });
    const auth = useAuthStore();
    await auth.ready();
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    expect(readPending()).not.toBeNull();
    await auth.switchCompany(C2);
    expect(readPending()).toBeNull();
    expect(useWorkspaceStore().pendingDropped).toBe(true);
    expect(await retryPending()).toBeNull();
    expect(callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH")).toHaveLength(1);
  });

  it("a pending write from another account is never replayed", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ account: account({ id: "b2", email: "b@example.com" }) }),
    });
    // 上一個帳號留下的 pending（例如同一個分頁先登出、別人登入後重新整理）
    savePending({ key: "abcdefgh12", method: "POST", path: "/api/v1/crm/records", body: {}, version: 0, accountId: "a1", companyId: C1 });
    const auth = useAuthStore();
    await auth.ready();
    const err = await retryPending().catch((e: unknown) => e as ApiError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).message).toContain("上次操作的結果無法確認，請先檢查資料");
    expect(readPending()).toBeNull();
    expect(callsTo(fetchMock, "/api/v1/crm/records")).toHaveLength(0);
  });

  it("logout drops the pending write, company header and csrf, and warns after the next login", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": prodView(),
      "POST /api/v1/auth/logout": { status: "logged_out" },
      "POST /api/v1/auth/login": session(),
      "PATCH /api/v1/crm/records/r1": () => json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }),
    });
    const { wrapper, router } = await mountApp("/account");
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    const auth = useAuthStore();
    await auth.logout();
    expect(getCompanyId()).toBeNull();
    expect(getSession().csrf).toBe("");
    expect(readPending()).toBeNull();
    await router.push("/login");
    await settle();
    await auth.login({ email: "boss@example.com", password: "x" });
    await router.push("/account");
    await settle();
    expect(wrapper.get("[data-testid=pending-dropped]").text()).toContain("上次操作的結果無法確認，請先檢查資料");
    expect(callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH")).toHaveLength(1);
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

  it("another account logging in refetches the company data", async () => {
    let who: "a" | "b" = "a";
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": () => json(200, who === "a" ? prodView(C1, "csrf-a") : prodView(C2, "csrf-b")),
      "POST /api/v1/auth/logout": { status: "logged_out" },
      "POST /api/v1/auth/login": () =>
        json(200, session({ account: account({ id: "b2", email: "b@example.com" }), companies: [{ id: C2, name: "第二間公司", tax_id: "12345675", roles: ["owner"] }], active_company_id: C2, csrf: "csrf-login-b" })),
    });
    const { router } = await mountApp("/overview");
    const store = useWorkspaceStore();
    expect(store.companyView?.company.id).toBe(C1);
    const auth = useAuthStore();
    await auth.logout();
    expect(store.companyView).toBeNull();
    expect(store.loaded).toBe(false);
    await router.push("/login");
    await settle();
    who = "b";
    await auth.login({ email: "b@example.com", password: "x" });
    await router.push("/overview");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/workspace/view", "GET")).toHaveLength(2);
    expect(store.companyView?.company.id).toBe(C2);
    const last = callsTo(fetchMock, "/api/v1/workspace/view", "GET")[1];
    expect(header(last, "X-Company-Id")).toBe(C2);
  });

  it("401 clears the company header and csrf", async () => {
    let expired = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/crm/records": () =>
        expired ? json(401, { error: { code: "auth_required", message: "請先登入" } }) : json(200, { items: [] }),
    });
    const { router } = await mountApp("/account");
    expect(getCompanyId()).toBe(C1);
    expired = true;
    await get("/api/v1/crm/records").catch(() => undefined);
    await settle();
    expect(getCompanyId()).toBeNull();
    expect(getSession().csrf).toBe("");
    expect(router.currentRoute.value.name).toBe("login");
  });

  it("fetchText and downloadFile send the company header and report auth_required", async () => {
    const { downloadFile, fetchText } = await import("../src/lib/download");
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/x.csv": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
    });
    const auth = useAuthStore();
    await auth.ready();
    const seen = vi.fn();
    onAuthRequired(seen);
    expect(await fetchText("/api/v1/x.csv")).toEqual({ error: "請先登入" });
    expect(await downloadFile("/api/v1/x.csv", "x.csv")).toBe("請先登入");
    expect(seen).toHaveBeenCalledTimes(2);
    for (const call of callsTo(fetchMock, "/api/v1/x.csv", "GET")) expect(header(call, "X-Company-Id")).toBe(C1);
    onAuthRequired(null);
  });

  it("fetchText in simulation keeps the original request", async () => {
    const { fetchText } = await import("../src/lib/download");
    const fetchMock = stubApi({ "/api/v1/x.csv": () => new Response("a,b", { status: 200 }) });
    expect(await fetchText("/api/v1/x.csv")).toEqual({ text: "a,b" });
    expect(fetchMock).toHaveBeenCalledWith("/api/v1/x.csv", { credentials: "same-origin" });
  });

  it("a view response that arrives after a company switch is discarded", async () => {
    let release!: (r: Response) => void;
    const slow = hold(new Promise<Response>((r) => (release = r)));
    let first = true;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": () => {
        if (first) {
          first = false;
          return slow;
        }
        return json(200, prodView(C2, "csrf-c2-view"));
      },
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["sales"] },
    });
    const auth = useAuthStore();
    await auth.ready();
    const store = useWorkspaceStore();
    const loading = store.ready();
    await settle();
    await auth.switchCompany(C2);
    release(json(200, prodView(C1, "csrf-stale")));
    await loading;
    await settle();
    expect(store.companyView?.company.id).toBe(C2);
    expect(getSession().csrf).toBe("csrf-c2-view");
  });

  it("company_missing reloads the company list and moves to the next company", async () => {
    let removed = false;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        json(200, removed ? session({ companies: [session().companies[1]], active_company_id: C2 }) : session()),
      "/api/v1/workspace/view": (_url: string, init: RequestInit) => {
        const company = new Headers(init.headers).get("X-Company-Id");
        if (company === C1) {
          removed = true;
          return json(404, { error: { code: "company_missing", message: "找不到公司" } });
        }
        return json(200, prodView(C2));
      },
    });
    const { router } = await mountApp("/overview");
    await vi.waitFor(() => expect(useWorkspaceStore().companyView?.company.id).toBe(C2), { timeout: 5000 });
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(useAuthStore().activeCompanyId).toBe(C2);
    expect(callsTo(fetchMock, "/api/v1/auth/me", "GET")).toHaveLength(2);
  });

  it("company_missing with no company left goes to the create-company page", async () => {
    let removed = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        json(200, removed ? session({ companies: [], active_company_id: null }) : session({ companies: [session().companies[0]] })),
      "/api/v1/workspace/view": () => {
        removed = true;
        return json(404, { error: { code: "company_missing", message: "找不到公司" } });
      },
    });
    const { router } = await mountApp("/overview");
    await vi.waitFor(() => expect(router.currentRoute.value.name).toBe("company-create"), { timeout: 5000 });
  });

  it("a non-401 failure while checking the login shows a retry instead of the login page", async () => {
    let down = true;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => (down ? json(503, { error: { code: "unavailable", message: "暫時無法服務" } }) : json(200, session())),
      "/api/v1/workspace/view": prodView(),
    });
    const { wrapper, router } = await mountApp("/account");
    expect(router.currentRoute.value.name).toBe("account");
    expect(wrapper.get("[data-testid=auth-check-failed]").text()).toContain("無法確認登入狀態，請重新讀取");
    down = false;
    await wrapper.get("[data-testid=auth-check-retry]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=auth-check-failed]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=page-account]").exists()).toBe(true);
  });

  it("a failed health check is retried later", async () => {
    let down = true;
    stubApi({
      "/api/health": () => (down ? json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }) : json(200, PROD_HEALTH)),
    });
    const auth = useAuthStore();
    await auth.loadHealth();
    expect(auth.mode).toBe("simulation");
    down = false;
    await auth.loadHealth();
    expect(auth.mode).toBe("production");
  });

  it("a stale csrf is refreshed once and the write is resent with the same key", async () => {
    let csrfNow = "csrf-1";
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, session({ csrf: csrfNow })),
      "PATCH /api/v1/crm/records/r1": (_url: string, init: RequestInit) =>
        new Headers(init.headers).get("x-csrf-token") === "csrf-other-tab"
          ? json(200, { result: "r1", version: 9 })
          : json(403, { error: { code: "csrf_invalid", message: "CSRF 驗證失敗" } }),
    });
    const auth = useAuthStore();
    await auth.ready();
    // 另一個分頁切換了公司，csrf 已經輪換
    csrfNow = "csrf-other-tab";
    const res = await mutate<{ result: string }>("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 });
    expect(res.result).toBe("r1");
    const [first, again] = callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH");
    expect(header(again, "Idempotency-Key")).toBe(header(first, "Idempotency-Key"));
    expect(header(again, "x-csrf-token")).toBe("csrf-other-tab");
    expect(header(again, "If-Match-Record")).toBe("3");
    expect(getSession().csrf).toBe("csrf-other-tab");
    expect(readPending()).toBeNull();
  });

  it("a stale csrf is resent only once, then explained in plain words", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "POST /api/v1/crm/records": () => json(403, { error: { code: "csrf_invalid", message: "CSRF 驗證失敗" } }),
    });
    const auth = useAuthStore();
    await auth.ready();
    const err = await mutate("POST", "/api/v1/crm/records", { name: "甲" }).catch((e: unknown) => e as ApiError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe("csrf_invalid");
    expect((err as ApiError).message).toBe("這個分頁的登入資訊已過期，請重新整理");
    const writes = callsTo(fetchMock, "/api/v1/crm/records", "POST");
    expect(writes).toHaveLength(2);
    expect(header(writes[1], "Idempotency-Key")).toBe(header(writes[0], "Idempotency-Key"));
    expect(callsTo(fetchMock, "/api/v1/auth/me", "GET")).toHaveLength(2);
    expect(readPending()).toBeNull();
  });

  it("a stale csrf in simulation mode is not resent", async () => {
    const fetchMock = stubApi({
      "POST /api/v1/crm/records": () => json(403, { error: { code: "csrf_invalid", message: "CSRF 驗證失敗" } }),
    });
    await mutate("POST", "/api/v1/crm/records", { name: "甲" }).catch(() => undefined);
    expect(callsTo(fetchMock, "/api/v1/crm/records", "POST")).toHaveLength(1);
    expect(callsTo(fetchMock, "/api/v1/auth/me", "GET")).toHaveLength(0);
  });

  it("a pending write from another session of the same account is not replayed", async () => {
    let sessionId = "s1";
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, session({ session_id: sessionId })),
      "PATCH /api/v1/crm/records/r1": () => json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }),
    });
    const auth = useAuthStore();
    await auth.ready();
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    expect(readPending()).toMatchObject({ accountId: "a1", companyId: C1, sessionId: "s1" });
    // 重新登入（同一個帳號、新的工作階段）
    sessionId = "s2";
    await auth.me();
    const err = await retryPending().catch((e: unknown) => e as ApiError);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).message).toContain("上次操作的結果無法確認，請先檢查資料");
    expect(readPending()).toBeNull();
    expect(callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH")).toHaveLength(1);
  });

  it("a pending write from the same session is replayed", async () => {
    let fail = true;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ session_id: "s1" }),
      "PATCH /api/v1/crm/records/r1": () =>
        fail ? json(502, { error: { code: "bad_gateway", message: "閘道錯誤" } }) : json(200, { result: "r1", version: 9 }),
    });
    const auth = useAuthStore();
    await auth.ready();
    await mutate("PATCH", "/api/v1/crm/records/r1", { name: "甲" }, { recordVersion: 3 }).catch(() => undefined);
    await auth.me();
    fail = false;
    await retryPending();
    expect(callsTo(fetchMock, "/api/v1/crm/records/r1", "PATCH")).toHaveLength(2);
  });

  it("an email link page stays usable when the login check fails", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(503, { error: { code: "unavailable", message: "暫時無法服務" } }),
      "POST /api/v1/auth/verify": { status: "verified" },
    });
    const { wrapper, router } = await mountApp("/verify");
    expect(router.currentRoute.value.name).toBe("verify");
    expect(wrapper.find("[data-testid=auth-check-failed]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=page-verify]").exists()).toBe(true);
  });
});
