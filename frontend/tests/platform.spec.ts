import { mount } from "@vue/test-utils";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createMemoryHistory } from "vue-router";
import { bodyOf, callsTo, header, settle, stubApi, waitFor } from "./authHarness";
import { json } from "./overviewHarness";
import PlatformApp from "../src/platform/PlatformApp.vue";
import { captureInviteToken, holdInviteToken, OPERATOR_CHANGED, peekInviteToken, reauthRequest, setOperator, supportEntryUrl } from "../src/platform/platformApi";
import { createPlatformRouter } from "../src/platform/router";

/**
 * 平台管理後台（platform.html，子專案 6 Task 14）。T23 在這裡追加案例。
 */

const P = "/api/v1/platform";
const CO = "33333333-3333-4333-8333-333333333333";

const ALL_CAPS = ["bills.manage", "companies.manage", "companies.read", "health.read", "operators.manage", "plans.manage", "support.view"];

function me(role: "admin" | "billing" | "operator" = "admin", csrf = "csrf-platform") {
  const caps: Record<string, string[]> = {
    admin: ALL_CAPS,
    billing: ["bills.manage", "companies.read"],
    operator: ["companies.read", "health.read", "support.view"],
  };
  const labels = { admin: "管理員（後端）", billing: "帳務（後端）", operator: "營運客服（後端）" };
  const ids = { admin: "op-admin", billing: "op-billing", operator: "op-operator" };
  return { id: ids[role], email: `${role}@example.com`, display_name: "陳大文", role, role_label: labels[role], capabilities: caps[role], csrf };
}

const COMPANIES = {
  items: [
    {
      id: CO,
      name: "甲商行",
      tax_id: "04595257",
      plan_code: "standard",
      plan_name: "標準方案（後端）",
      status: "active",
      status_label: "使用中（後端）",
      read_only_reason: null,
      members: 3,
      usage: { inv_item: 2, "crm_record.customer": 5, sal_order: 0 },
      last_activity_at: "2026-11-20T02:00:00Z",
      created_at: "2026-11-01T02:00:00Z",
    },
  ],
  next_cursor: null,
  status_options: [
    { value: "trialing", label: "試用中（後端）" },
    { value: "active", label: "使用中（後端）" },
  ],
  collections: [
    { name: "crm_record.customer", label: "客戶（後端）" },
    { name: "inv_item", label: "商品（後端）" },
    { name: "sal_order", label: "銷貨單（後端）" },
  ],
};

function detail(status = "active") {
  return {
    ...COMPANIES.items[0],
    status,
    subscription: {
      plan_code: "standard",
      cycle: "monthly",
      cycle_label: "月繳（後端）",
      extra_seats: 0,
      status,
      status_label: "使用中（後端）",
      trial_ends_at: null,
      current_period_start: "2026-11-01T00:00:00Z",
      current_period_end: "2026-12-01T00:00:00Z",
      grace_ends_at: null,
      cancel_requested_at: null,
      read_only_until: null,
      purge_after: null,
      pending_plan_code: null,
      suspended_reason: null,
    },
    bills: [],
    owners: [{ email: "owner@example.com" }],
    collections: COMPANIES.collections,
    cycle_options: [
      { value: "monthly", label: "月繳（後端）" },
      { value: "yearly", label: "年繳（後端）" },
    ],
    extend_trial_days: { min: 1, max: 14 },
  };
}

const mounted: { unmount: () => void }[] = [];

async function mountPlatform(path: string) {
  const router = createPlatformRouter(createMemoryHistory());
  const wrapper = mount(PlatformApp, { global: { plugins: [router] }, attachTo: document.body });
  mounted.push(wrapper);
  await router.push(path);
  await settle();
  return { wrapper, router };
}

function click(wrapper: ReturnType<typeof mount>, selector: string): void {
  (wrapper.get(selector).element as HTMLButtonElement).click();
}

/** 對話框以 Teleport 掛在 body 下。 */
function inBody<T extends Element = HTMLElement>(selector: string): T {
  const el = document.body.querySelector<T>(selector);
  if (!el) throw new Error(`找不到 ${selector}`);
  return el;
}

async function typeInto(selector: string, value: string): Promise<void> {
  const el = inBody<HTMLInputElement | HTMLTextAreaElement>(selector);
  el.value = value;
  el.dispatchEvent(new Event("input"));
  await settle();
}

beforeEach(() => {
  setOperator(null);
  holdInviteToken(null);
  reauthRequest.value = null;
  window.sessionStorage.clear();
  window.localStorage.clear();
});

afterEach(() => {
  for (const w of mounted.splice(0)) w.unmount();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

describe("platform console", () => {
  it("login posts totp and routes to companies", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: () => json(401, { error: { code: "platform_auth_required", message: "請先登入平台管理後台" } }),
      [`POST ${P}/auth/login`]: () => json(200, me("admin")),
      [`${P}/companies`]: COMPANIES,
    });
    const { wrapper, router } = await mountPlatform("/companies");
    // 沒有工作階段：到登入頁，色帶與標題「星軌平台管理」
    expect(router.currentRoute.value.name).toBe("login");
    expect(wrapper.find("[data-testid=platform-band]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=platform-title]").text()).toBe("星軌平台管理");
    expect(wrapper.find("[data-testid=platform-nav-companies]").exists()).toBe(false);

    await wrapper.get("[data-testid=platform-login-email]").setValue(" admin@example.com ");
    await wrapper.get("[data-testid=platform-login-password]").setValue("correct horse battery");
    // 驗證碼不是 6 位數字：不送出
    await wrapper.get("[data-testid=platform-login-totp]").setValue("12");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${P}/auth/login`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=platform-login-error]").text()).toContain("6 位數字");

    await wrapper.get("[data-testid=platform-login-totp]").setValue("123456");
    await wrapper.get("form").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, `${P}/auth/login`);
    expect(bodyOf(call)).toEqual({ email: "admin@example.com", password: "correct horse battery", totp: "123456" });
    expect(router.currentRoute.value.name).toBe("companies");
    expect(wrapper.find("[data-testid=platform-companies]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=platform-operator]").text()).toBe("陳大文・管理員（後端）");
    // 公司端的 API 一律沒有呼叫（兩個入口不共用工作階段）
    expect(fetchMock.mock.calls.every((c) => String(c[0]).startsWith(P))).toBe(true);
  });

  it("login failure shows the backend message verbatim", async () => {
    stubApi({
      [`${P}/me`]: () => json(401, { error: { code: "platform_auth_required", message: "請先登入平台管理後台" } }),
      [`POST ${P}/auth/login`]: () => json(401, { error: { code: "platform_auth_required", message: "帳號、密碼或驗證碼不正確（後端）" } }),
    });
    const { wrapper, router } = await mountPlatform("/login");
    await wrapper.get("[data-testid=platform-login-email]").setValue("admin@example.com");
    await wrapper.get("[data-testid=platform-login-password]").setValue("wrong");
    await wrapper.get("[data-testid=platform-login-totp]").setValue("000000");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=platform-login-error]").text()).toBe("帳號、密碼或驗證碼不正確（後端）");
    expect(router.currentRoute.value.name).toBe("login");
  });

  it("reauth dialog retries original request", async () => {
    let suspendCalls = 0;
    const fetchMock = stubApi({
      [`${P}/me`]: me("admin"),
      [`${P}/companies/${CO}`]: () => json(200, detail(suspendCalls >= 2 ? "suspended" : "active")),
      [`POST ${P}/companies/${CO}/suspend`]: () => {
        suspendCalls += 1;
        if (suspendCalls === 1) return json(401, { error: { code: "platform_reauth_required", message: "這項操作需要再次輸入兩步驟驗證碼（後端）" } });
        return json(200, { result: { company_id: CO }, replayed: false });
      },
      [`POST ${P}/auth/reauth`]: (_url: string, init: RequestInit) =>
        bodyOf([null, init]).totp === "654321"
          ? json(200, { reauth_until: "2026-11-20T03:05:00Z" })
          : json(401, { error: { code: "totp_invalid", message: "驗證碼不正確（後端）" } }),
    });
    const { wrapper } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-suspend]");
    await settle();
    await typeInto("[data-testid=company-suspend-reason]", "濫用 API");
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();

    // 第一次 401 platform_reauth_required：開重新驗證對話框，說明照登後端
    expect(inBody("[data-testid=reauth-message]").textContent).toBe("這項操作需要再次輸入兩步驟驗證碼（後端）");
    expect(callsTo(fetchMock, `${P}/companies/${CO}/suspend`)).toHaveLength(1);
    // 驗證碼錯誤：照登後端的訊息，原請求還沒重送
    await typeInto("[data-testid=reauth-code]", "111111");
    inBody<HTMLButtonElement>("[data-testid=reauth-submit]").click();
    await settle();
    expect(inBody("[data-testid=reauth-error]").textContent).toBe("驗證碼不正確（後端）");
    expect(callsTo(fetchMock, `${P}/companies/${CO}/suspend`)).toHaveLength(1);

    await typeInto("[data-testid=reauth-code]", "654321");
    inBody<HTMLButtonElement>("[data-testid=reauth-submit]").click();
    await settle();
    const reauthCalls = callsTo(fetchMock, `${P}/auth/reauth`);
    expect(bodyOf(reauthCalls[1])).toEqual({ totp: "654321" });
    expect(header(reauthCalls[1], "X-CSRF-Token")).toBe("csrf-platform");

    // 原請求以同一把 key、同一份內容重送一次，並帶 csrf
    const calls = callsTo(fetchMock, `${P}/companies/${CO}/suspend`);
    expect(calls).toHaveLength(2);
    expect(bodyOf(calls[0])).toEqual({ reason: "濫用 API" });
    expect(bodyOf(calls[1])).toEqual({ reason: "濫用 API" });
    const key = header(calls[0], "Idempotency-Key");
    expect(key).toBeTruthy();
    expect(header(calls[1], "Idempotency-Key")).toBe(key);
    expect(header(calls[1], "X-CSRF-Token")).toBe("csrf-platform");
    expect(document.body.querySelector("[data-testid=reauth-dialog]")).toBeNull();
    expect(wrapper.get("[data-testid=company-done]").text()).toContain("已停權");
    // 停權後改顯示「解除停權」
    expect(wrapper.find("[data-testid=company-unsuspend]").exists()).toBe(true);
  });

  it("cancelling reauth does not resend and session loss returns to login", async () => {
    let lost = false;
    const fetchMock = stubApi({
      [`${P}/me`]: me("admin"),
      [`${P}/companies/${CO}`]: () =>
        lost ? json(401, { error: { code: "platform_auth_required", message: "請先登入平台管理後台" } }) : json(200, detail()),
      [`${P}/companies`]: () => json(401, { error: { code: "platform_auth_required", message: "請先登入平台管理後台" } }),
      [`POST ${P}/companies/${CO}/extend-trial`]: () =>
        json(401, { error: { code: "platform_reauth_required", message: "這項操作需要再次輸入兩步驟驗證碼（後端）" } }),
    });
    const { wrapper, router } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-extend-trial]");
    await settle();
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();
    expect(document.body.querySelector("[data-testid=reauth-dialog]")).not.toBeNull();
    // 取消：原本的操作不送出，對話框顯示後端的說明
    const cancel = Array.from(document.body.querySelectorAll<HTMLButtonElement>("button")).find((b) => b.textContent?.trim() === "取消" && b.closest("[role=dialog]")?.querySelector("[data-testid=reauth-dialog]"));
    cancel?.click();
    await settle();
    expect(callsTo(fetchMock, `${P}/companies/${CO}/extend-trial`)).toHaveLength(1);
    expect(inBody("[data-testid=company-action-error]").textContent).toBe("這項操作需要再次輸入兩步驟驗證碼（後端）");

    // 已登入時任何請求回 401 platform_auth_required：回到登入頁並說明
    lost = true;
    await router.push("/companies");
    await settle();
    await waitFor(() => router.currentRoute.value.name === "login");
    expect(router.currentRoute.value.name).toBe("login");
    expect(wrapper.find("[data-testid=platform-login-expired]").exists()).toBe(true);
  });

  it("company list shows usage and no business fields", async () => {
    const fetchMock = stubApi({ [`${P}/me`]: me("operator"), [`${P}/companies`]: COMPANIES });
    const { wrapper } = await mountPlatform("/");
    expect(wrapper.find("[data-testid=platform-companies]").exists()).toBe(true);
    const heads = wrapper.findAll("[data-testid=companies-table] th").map((th) => th.text());
    expect(heads).toEqual(["名稱", "統編", "方案", "狀態", "成員數", "用量", "最後活動時間", "建立時間"]);
    const row = wrapper.get(`[data-testid=company-row-${CO}]`);
    const cells = row.findAll("td");
    expect(cells).toHaveLength(8);
    expect(cells.map((td) => td.attributes("data-label"))).toEqual(heads);
    expect(cells[0].text()).toBe("甲商行");
    expect(cells[1].text()).toBe("04595257");
    // 名稱照登後端：方案、狀態與各集合
    expect(cells[2].text()).toBe("標準方案（後端）");
    expect(cells[3].text()).toBe("使用中（後端）");
    expect(cells[4].text()).toBe("3");
    expect(cells[5].get("[data-testid=usage-total]").text()).toBe("7");
    expect(cells[5].text()).toContain("客戶（後端） 5");
    expect(cells[5].text()).toContain("商品（後端） 2");
    expect(cells[5].text()).not.toContain("銷貨單");
    // 狀態篩選的選項照登後端；查詢帶 q 與 status
    expect(wrapper.findAll("[data-testid=companies-status] option").map((o) => o.text())).toEqual(["全部", "試用中（後端）", "使用中（後端）"]);
    await wrapper.get("[data-testid=companies-q]").setValue(" 0459 ");
    await wrapper.get("[data-testid=companies-status]").setValue("active");
    await wrapper.get("form[role=search]").trigger("submit");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${P}/companies?q=0459&status=active`)).toBe(true);
    // 營運客服的導覽：公司、平台健康、支援；沒有帳單、方案設定與營運人員
    expect(wrapper.findAll("[data-testid^=platform-nav-]").map((a) => a.text())).toEqual(["公司", "平台健康", "支援"]);
  });

  it("support enter opens new tab with grant url", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: me("operator"),
      [`${P}/support/grants`]: [{ id: 3, company_id: CO, company_name: "甲商行", expires_at: "2026-11-21T01:00:00Z" }],
      [`POST ${P}/support/grants/3/enter`]: () =>
        json(200, { grant_id: 3, company_id: CO, url: "/?support_token=tok_abcdefghijklmnopqrstuvwxyz", app_url: "https://erp.example.com/?support_token=tok_abcdefghijklmnopqrstuvwxyz" }),
    });
    const tab = { opener: {} as unknown, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const { wrapper } = await mountPlatform("/support");
    expect(wrapper.get("[data-testid=support-grant-3]").text()).toContain("甲商行");
    click(wrapper, "[data-testid=support-enter-3]");
    await settle();
    // 按下時先開新分頁並切斷 opener，拿到入口後前往後端給的 app_url（一般前端的網域，不是平台後台的網域）
    expect(open).toHaveBeenCalledWith("", "_blank");
    expect(tab.opener).toBeNull();
    const [call] = callsTo(fetchMock, `${P}/support/grants/3/enter`);
    expect(header(call, "X-CSRF-Token")).toBe("csrf-platform");
    expect(tab.location.href).toBe("https://erp.example.com/?support_token=tok_abcdefghijklmnopqrstuvwxyz");
    expect(tab.close).not.toHaveBeenCalled();
    // 平台分頁本身不離開
    expect(wrapper.find("[data-testid=platform-support]").exists()).toBe(true);
  });

  it("support enter failure closes the tab and shows the backend message", async () => {
    stubApi({
      [`${P}/me`]: me("operator"),
      [`${P}/support/grants`]: [{ id: 3, company_id: CO, company_name: "甲商行", expires_at: "2026-11-21T01:00:00Z" }],
      [`POST ${P}/support/grants/3/enter`]: () => json(404, { error: { code: "support_grant_missing", message: "授權已失效（後端）" } }),
    });
    const tab = { opener: {} as unknown, location: { href: "" }, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const { wrapper } = await mountPlatform("/support");
    click(wrapper, "[data-testid=support-enter-3]");
    await settle();
    expect(tab.close).toHaveBeenCalled();
    expect(tab.location.href).toBe("");
    expect(wrapper.get("[data-testid=support-error]").text()).toBe("授權已失效（後端）");
  });

  it("support entry falls back to the relative url only without app_url", () => {
    expect(supportEntryUrl({ url: "/?support_token=t", app_url: "https://erp.example.com/?support_token=t" }, "https://admin.example.com")).toBe(
      "https://erp.example.com/?support_token=t",
    );
    expect(supportEntryUrl({ url: "/?support_token=t", app_url: null }, "https://admin.example.com")).toBe("https://admin.example.com/?support_token=t");
  });

  it("csrf refresh resends once for the same operator and never loops", async () => {
    let csrfNow = "csrf-new";
    let calls = 0;
    const fetchMock = stubApi({
      [`${P}/me`]: () => json(200, me("admin", csrfNow)),
      [`${P}/companies/${CO}`]: () => json(200, detail()),
      [`POST ${P}/companies/${CO}/unsuspend`]: (_url: string, init: RequestInit) => {
        calls += 1;
        const sent = new Headers(init.headers).get("X-CSRF-Token");
        return sent === "csrf-new" && calls === 2
          ? json(200, { result: { company_id: CO }, replayed: false })
          : json(403, { error: { code: "csrf_invalid", message: "工作區驗證失敗（後端）" } });
      },
    });
    setOperator(me("admin", "csrf-old"));
    const { wrapper } = await mountPlatform(`/companies/${CO}`);
    // detail 不是 suspended：直接呼叫解除停權的路徑，用頁面的 write 送
    const { write, PLATFORM_API } = await import("../src/platform/platformApi");
    await write("POST", PLATFORM_API.companyAction(CO, "unsuspend"), {});
    const sentCalls = callsTo(fetchMock, `${P}/companies/${CO}/unsuspend`);
    expect(sentCalls).toHaveLength(2);
    expect(header(sentCalls[0], "X-CSRF-Token")).toBe("csrf-old");
    expect(header(sentCalls[1], "X-CSRF-Token")).toBe("csrf-new");
    expect(header(sentCalls[1], "Idempotency-Key")).toBe(header(sentCalls[0], "Idempotency-Key"));
    // 換了 csrf 之後仍然 403：丟出錯誤，只重送一次，不會一直重試
    csrfNow = "csrf-other";
    calls = 10;
    await expect(write("POST", PLATFORM_API.companyAction(CO, "unsuspend"), {})).rejects.toMatchObject({ code: "csrf_invalid" });
    expect(callsTo(fetchMock, `${P}/companies/${CO}/unsuspend`)).toHaveLength(4);
    expect(wrapper.find("[data-testid=platform-company]").exists()).toBe(true);
  });

  it("csrf refresh that finds another operator does not resend and returns to login", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: () => json(200, { ...me("admin", "csrf-b"), id: "op-someone-else", email: "b@example.com" }),
      [`${P}/companies/${CO}`]: () => json(200, detail()),
      [`POST ${P}/companies/${CO}/suspend`]: () => json(403, { error: { code: "csrf_invalid", message: "工作區驗證失敗（後端）" } }),
    });
    setOperator(me("admin", "csrf-a"));
    const { wrapper, router } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-suspend]");
    await settle();
    await typeInto("[data-testid=company-suspend-reason]", "濫用");
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();
    // 不以另一位營運人員的名義重送
    expect(callsTo(fetchMock, `${P}/companies/${CO}/suspend`)).toHaveLength(1);
    await waitFor(() => router.currentRoute.value.name === "login");
    expect(router.currentRoute.value.name).toBe("login");
    expect(wrapper.find("[data-testid=platform-operator]").exists()).toBe(false);
    expect(OPERATOR_CHANGED).toContain("請重新登入");
  });

  it("reauth and logout recover from a rotated csrf", async () => {
    let suspendCalls = 0;
    const fetchMock = stubApi({
      [`${P}/me`]: () => json(200, me("admin", "csrf-new")),
      [`${P}/companies/${CO}`]: () => json(200, detail()),
      [`POST ${P}/companies/${CO}/suspend`]: () => {
        suspendCalls += 1;
        return suspendCalls === 1
          ? json(401, { error: { code: "platform_reauth_required", message: "需要再次輸入驗證碼（後端）" } })
          : json(200, { result: { company_id: CO }, replayed: false });
      },
      [`POST ${P}/auth/reauth`]: (_url: string, init: RequestInit) =>
        new Headers(init.headers).get("X-CSRF-Token") === "csrf-new"
          ? json(200, { reauth_until: "2026-11-20T03:05:00Z" })
          : json(403, { error: { code: "csrf_invalid", message: "工作區驗證失敗（後端）" } }),
      [`POST ${P}/auth/logout`]: (_url: string, init: RequestInit) =>
        new Headers(init.headers).get("X-CSRF-Token") === "csrf-newer"
          ? json(200, { status: "ok" })
          : json(403, { error: { code: "csrf_invalid", message: "工作區驗證失敗（後端）" } }),
    });
    setOperator(me("admin", "csrf-old"));
    const { wrapper, router } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-suspend]");
    await settle();
    await typeInto("[data-testid=company-suspend-reason]", "濫用");
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();
    await typeInto("[data-testid=reauth-code]", "654321");
    inBody<HTMLButtonElement>("[data-testid=reauth-submit]").click();
    await settle();
    // 重新驗證遇到 csrf_invalid：換 csrf 後再送一次，通過後原請求重送
    const reauthCalls = callsTo(fetchMock, `${P}/auth/reauth`);
    expect(reauthCalls.map((c) => header(c, "X-CSRF-Token"))).toEqual(["csrf-old", "csrf-new"]);
    expect(suspendCalls).toBe(2);
    expect(wrapper.get("[data-testid=company-done]").text()).toContain("已停權");

    // 登出遇到 csrf_invalid：換 csrf 後再登出一次，不論結果都回到登入頁
    stubApi({
      [`${P}/me`]: () => json(200, me("admin", "csrf-newer")),
      [`POST ${P}/auth/logout`]: (_url: string, init: RequestInit) =>
        new Headers(init.headers).get("X-CSRF-Token") === "csrf-newer"
          ? json(200, { status: "ok" })
          : json(403, { error: { code: "csrf_invalid", message: "工作區驗證失敗（後端）" } }),
    });
    click(wrapper, "[data-testid=platform-logout]");
    await settle();
    await waitFor(() => router.currentRoute.value.name === "login");
    const fetchNow = globalThis.fetch as unknown as typeof fetchMock;
    expect(callsTo(fetchNow, `${P}/auth/logout`).map((c) => header(c, "X-CSRF-Token"))).toEqual(["csrf-new", "csrf-newer"]);
    expect(router.currentRoute.value.name).toBe("login");
  });

  it("trial extension range comes from the backend", async () => {
    stubApi({ [`${P}/me`]: me("admin"), [`${P}/companies/${CO}`]: () => json(200, detail()) });
    const { wrapper } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-extend-trial]");
    await settle();
    expect(inBody("[data-testid=company-trial-range]").textContent).toContain("1 到 14 天");
    expect(inBody<HTMLInputElement>("[data-testid=company-trial-days]").max).toBe("14");
    await typeInto("[data-testid=company-trial-days]", "20");
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();
    expect(inBody("[data-testid=company-action-error]").textContent).toBe("延長天數請輸入 1 到 14 的整數。");
  });

  it("plan edit sends modules only when the set changed", async () => {
    const plan = {
      code: "standard",
      name: "標準方案",
      monthly_price: 1000,
      yearly_price: 10000,
      extra_seat_monthly_price: 100,
      extra_seat_yearly_price: 1000,
      seats: 5,
      record_limit: null,
      rate_limit_per_minute: 600,
      // 儲存順序與模組登記順序不同
      modules: ["inventory", "sales"],
      module_labels: ["庫存（後端）", "銷售（後端）"],
      api_keys: null,
      active: true,
      sort: 1,
    };
    const fetchMock = stubApi({
      [`${P}/me`]: me("admin"),
      [`${P}/plans`]: { plans: [plan], modules: [{ code: "sales", label: "銷售（後端）" }, { code: "inventory", label: "庫存（後端）" }, { code: "crm", label: "客戶（後端）" }] },
      [`PATCH ${P}/plans/standard`]: () => json(200, { result: { code: "standard" }, replayed: false }),
    });
    const { wrapper } = await mountPlatform("/plans");
    click(wrapper, "[data-testid=plan-edit-standard]");
    await settle();
    await typeInto("[data-testid=plan-monthly_price]", "1200");
    inBody<HTMLButtonElement>("[data-testid=plan-submit]").click();
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/plans/standard`, "PATCH")[0])).toEqual({ monthly_price: 1200 });

    click(wrapper, "[data-testid=plan-edit-standard]");
    await settle();
    const crm = Array.from(document.body.querySelectorAll<HTMLInputElement>("[data-testid=plan-modules] input")).find((i) => i.value === "crm");
    crm?.click();
    await settle();
    inBody<HTMLButtonElement>("[data-testid=plan-submit]").click();
    await settle();
    const second = bodyOf(callsTo(fetchMock, `${P}/plans/standard`, "PATCH")[1]);
    expect(Object.keys(second)).toEqual(["modules"]);
    expect(new Set(second.modules as string[])).toEqual(new Set(["inventory", "sales", "crm"]));
  });

  it("role hides actions", async () => {
    stubApi({ [`${P}/me`]: me("billing"), [`${P}/companies/${CO}`]: () => json(200, detail()) });
    const billing = await mountPlatform(`/companies/${CO}`);
    expect(billing.wrapper.find("[data-testid=platform-company]").exists()).toBe(true);
    // 帳務人員：看不到改方案、延長試用、停權；可以到帳單頁處理這家公司的帳單
    expect(billing.wrapper.text()).not.toContain("改方案");
    expect(billing.wrapper.find("[data-testid=company-plan]").exists()).toBe(false);
    expect(billing.wrapper.find("[data-testid=company-suspend]").exists()).toBe(false);
    expect(billing.wrapper.find("[data-testid=company-bills-link]").exists()).toBe(true);
    expect(billing.wrapper.findAll("[data-testid^=platform-nav-]").map((a) => a.text())).toEqual(["公司", "帳單"]);
    // 沒有能力的頁面導回首頁
    await billing.router.push("/plans");
    await settle();
    expect(billing.router.currentRoute.value.name).toBe("companies");

    setOperator(null);
    stubApi({ [`${P}/me`]: me("admin"), [`${P}/companies/${CO}`]: () => json(200, detail()) });
    const admin = await mountPlatform(`/companies/${CO}`);
    expect(admin.wrapper.get("[data-testid=company-plan]").text()).toBe("改方案");
    expect(admin.wrapper.find("[data-testid=company-suspend]").exists()).toBe(true);
  });

  it("change plan sends plan, cycle and seats with csrf and idempotency key", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: me("admin"),
      [`${P}/companies/${CO}`]: () => json(200, detail()),
      [`${P}/plans`]: {
        plans: [
          { code: "standard", name: "標準方案（後端）", active: true, modules: [], module_labels: [] },
          { code: "advanced", name: "進階方案（後端）", active: true, modules: [], module_labels: [] },
          { code: "legacy", name: "舊方案（後端）", active: false, modules: [], module_labels: [] },
        ],
        modules: [],
      },
      [`POST ${P}/companies/${CO}/plan`]: () => json(200, { result: { company_id: CO }, replayed: false }),
    });
    const { wrapper } = await mountPlatform(`/companies/${CO}`);
    click(wrapper, "[data-testid=company-plan]");
    await settle();
    const options = Array.from(inBody<HTMLSelectElement>("[data-testid=company-plan-code]").options).map((o) => o.textContent);
    expect(options).toEqual(["請選擇", "標準方案（後端）（standard）", "進階方案（後端）（advanced）"]);
    const select = inBody<HTMLSelectElement>("[data-testid=company-plan-code]");
    select.value = "advanced";
    select.dispatchEvent(new Event("change"));
    const cycle = inBody<HTMLSelectElement>("[data-testid=company-plan-cycle]");
    cycle.value = "yearly";
    cycle.dispatchEvent(new Event("change"));
    await typeInto("[data-testid=company-plan-seats]", "2");
    inBody<HTMLButtonElement>("[data-testid=company-action-submit]").click();
    await settle();
    const [call] = callsTo(fetchMock, `${P}/companies/${CO}/plan`);
    expect(bodyOf(call)).toEqual({ plan_code: "advanced", cycle: "yearly", extra_seats: 2 });
    expect(header(call, "X-CSRF-Token")).toBe("csrf-platform");
    expect(header(call, "Idempotency-Key")).toMatch(/^[A-Za-z0-9_-]{8,100}$/);
    expect(wrapper.get("[data-testid=company-done]").text()).toBe("已改方案。");
  });

  it("bills page marks paid and voids with the backend hint", async () => {
    const bill = {
      id: "b1",
      company_id: CO,
      company_name: "甲商行",
      period_start: "2026-12-01",
      period_end: "2026-12-31",
      plan_code: "standard",
      plan_name: "標準方案（後端）",
      cycle: "monthly",
      extra_seats: 0,
      amount_net: 1200,
      tax: 60,
      total: 1260,
      status: "open",
      status_label: "待付款（後端）",
      due_date: "2026-12-08",
      paid_at: null,
      payment_ref: null,
      einvoice_no: null,
      issued_at: "2026-11-24T00:00:00Z",
      voided_reason: null,
    };
    const fetchMock = stubApi({
      [`${P}/me`]: me("billing"),
      [`${P}/bills?company_id=${CO}`]: { items: [bill], next_cursor: null, status_options: [{ value: "open", label: "待付款（後端）" }] },
      [`POST ${P}/bills/issue`]: () => json(200, { result: { company_id: CO }, replayed: false }),
      [`POST ${P}/bills/b1/void`]: () => json(200, { result: { bill_id: "b1", hint: "請會計另外作廢出貨單（後端）" }, replayed: false }),
    });
    const { wrapper } = await mountPlatform(`/bills?company_id=${CO}`);
    const row = wrapper.get("[data-testid=bill-row-b1]");
    expect(row.text()).toContain("甲商行");
    expect(row.text()).toContain("NT$ 1,260");
    expect(row.text()).toContain("待付款（後端）");
    // 開立下一期帳單
    click(wrapper, "[data-testid=bills-issue]");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/bills/issue`)[0])).toEqual({ company_id: CO });
    // 作廢：照登後端給的處理提示
    click(wrapper, "[data-testid=bill-void-b1]");
    await settle();
    await typeInto("[data-testid=bill-action-text]", "重複開立");
    inBody<HTMLButtonElement>("[data-testid=bill-action-submit]").click();
    await settle();
    const [call] = callsTo(fetchMock, `${P}/bills/b1/void`);
    expect(bodyOf(call)).toEqual({ reason: "重複開立" });
    expect(header(call, "Idempotency-Key")).toBeTruthy();
    expect(wrapper.get("[data-testid=bills-hint]").text()).toBe("請會計另外作廢出貨單（後端）");
  });

  it("operator invite warns when mail was not sent", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: me("admin"),
      [`${P}/operators`]: {
        operators: [{ id: "o1", email: "admin@example.com", display_name: "陳大文", role: "admin", role_label: "管理員（後端）", disabled_at: null, created_at: "2026-11-01T00:00:00Z" }],
        invites: [],
        role_options: [
          { value: "operator", label: "營運客服（後端）" },
          { value: "billing", label: "帳務（後端）" },
        ],
      },
      [`POST ${P}/operators`]: () => json(200, { result: { invite_id: "i1", mail_sent: false, mail_hint: "邀請信沒有寄出，請稍後再邀請一次（後端）" }, replayed: false }),
    });
    const { wrapper } = await mountPlatform("/operators");
    expect(wrapper.findAll("[data-testid=operators-role] option").map((o) => o.text())).toEqual(["營運客服（後端）", "帳務（後端）"]);
    // 自己不能停用自己
    expect(wrapper.find("[data-testid=operator-disable-o1]").exists()).toBe(false);
    await wrapper.get("[data-testid=operators-email]").setValue("new@example.com");
    await wrapper.get("[data-testid=operators-role]").setValue("billing");
    await wrapper.get("[data-testid=operators-invite] form").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, `${P}/operators`);
    expect(bodyOf(call)).toEqual({ email: "new@example.com", role: "billing" });
    expect(header(call, "X-CSRF-Token")).toBe("csrf-platform");
    expect(header(call, "Idempotency-Key")).toBeTruthy();
    // 說明照登後端的 mail_hint
    expect(wrapper.get("[data-testid=operators-mail-warning]").text()).toBe("new@example.com：邀請信沒有寄出，請稍後再邀請一次（後端）");
    expect(wrapper.find("[data-testid=operators-done]").exists()).toBe(false);
  });

  it("accept invite reads the token from the fragment, sets up then accepts", async () => {
    const replaceState = vi.fn();
    const token = "a".repeat(64);
    const loc = { pathname: "/platform/accept-invite", search: "", hash: `#token=${token}` } as Location;
    expect(captureInviteToken(loc, { replaceState } as unknown as History)).toBe(true);
    // 權杖從網址移除，只存在記憶體
    expect(replaceState).toHaveBeenCalledWith(null, "", "/platform/accept-invite");
    expect(peekInviteToken()).toBe(token);
    // 其他網址不動
    const untouched = vi.fn();
    expect(captureInviteToken({ pathname: "/platform/companies", search: "", hash: "#x" } as Location, { replaceState: untouched } as unknown as History)).toBe(false);
    expect(untouched).not.toHaveBeenCalled();

    const uri = "otpauth://totp/%E6%98%9F%E8%BB%8C:new%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=%E6%98%9F%E8%BB%8C";
    const fetchMock = stubApi({
      [`POST ${P}/auth/accept/setup`]: () => json(200, { email: "new@example.com", role: "billing", role_label: "帳務（後端）", secret_uri: uri }),
      [`POST ${P}/auth/accept`]: () => json(200, { email: "new@example.com", role: "billing" }),
    });
    const { wrapper } = await mountPlatform("/accept-invite");
    // 先取得設定網址（不取用權杖），畫成 QR code 並顯示金鑰
    expect(bodyOf(callsTo(fetchMock, `${P}/auth/accept/setup`)[0])).toEqual({ token });
    expect(wrapper.get("[data-testid=platform-accept-who]").text()).toBe("new@example.com・帳務（後端）");
    await waitFor(() => wrapper.find("[data-testid=platform-accept-qr]").attributes("src")?.startsWith("data:image/svg+xml") ?? false);
    expect(wrapper.get("[data-testid=platform-accept-secret]").text()).toBe("JBSWY3DPEHPK3PXP");
    expect(callsTo(fetchMock, `${P}/auth/accept`)).toHaveLength(0);

    await wrapper.get("[data-testid=platform-accept-name]").setValue("陳大文");
    await wrapper.get("[data-testid=platform-accept-password]").setValue("correct horse battery");
    await wrapper.get("[data-testid=platform-accept-totp]").setValue("123456");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/auth/accept`)[0])).toEqual({ token, password: "correct horse battery", totp: "123456", display_name: "陳大文" });
    // 完成後金鑰與 QR code 從畫面消失、權杖清掉；瀏覽器儲存空間裡沒有任何一份
    expect(wrapper.find("[data-testid=platform-accept-done]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=platform-accept-qr]").exists()).toBe(false);
    expect(wrapper.html()).not.toContain("JBSWY3DPEHPK3PXP");
    expect(peekInviteToken()).toBeNull();
    for (const store of [window.localStorage, window.sessionStorage]) {
      for (let i = 0; i < store.length; i++) expect(store.getItem(store.key(i) ?? "")).not.toContain("JBSWY3DPEHPK3PXP");
    }
  });

  it("accept invite with an expired link shows the backend message", async () => {
    holdInviteToken("b".repeat(64));
    stubApi({ [`POST ${P}/auth/accept/setup`]: () => json(410, { error: { code: "token_invalid", message: "連結已失效（後端）" } }) });
    const { wrapper } = await mountPlatform("/accept-invite");
    expect(wrapper.get("[data-testid=platform-accept-error]").text()).toBe("連結已失效（後端）");
    expect(peekInviteToken()).toBeNull();
  });
});

describe("platform health", () => {
  const HEALTH = { jobs: [], consumers: [], error_rate_5m: 0, restore_drill: null };
  const DRILL = {
    status: "failed",
    status_label: "失敗（後端）",
    message: "還原演練失敗：1 張表的列數與備份當下不同：workspace",
    warnings: ["超過 48 小時沒有成功的還原演練（後端）", "備份沒有加密（後端）"],
    finished_at: "2026-11-20T20:00:00.000Z",
    last_ok_at: null,
    items: [
      { label: "演練時間（後端）", value: "2026/11/21 04:00" },
      { label: "列數比對（後端）", value: "1 張表與備份當下不同：workspace" },
    ],
  };

  it("restore drill shows the backend text verbatim", async () => {
    stubApi({ [`${P}/me`]: me("operator"), [`${P}/health`]: { ...HEALTH, restore_drill: DRILL } });
    const { wrapper } = await mountPlatform("/health");
    const drill = wrapper.get("[data-testid=health-drill]");
    expect(drill.get("[data-testid=health-drill-status]").text()).toBe("失敗（後端）");
    expect(drill.get("[data-testid=health-drill-message]").text()).toBe(DRILL.message);
    expect(drill.findAll("[data-testid=health-drill-warning]").map((w) => w.text())).toEqual(["超過 48 小時沒有成功的還原演練（後端）", "備份沒有加密（後端）"]);
    expect(drill.findAll("[data-testid=health-drill-item]").map((i) => i.text())).toEqual([
      "演練時間（後端）：2026/11/21 04:00",
      "列數比對（後端）：1 張表與備份當下不同：workspace",
    ]);
    // 沒有把後端的代碼或時間戳記當成標籤顯示
    expect(drill.text()).not.toContain("finished_at");
    expect(drill.text()).not.toContain("status");
  });

  it("restore drill never run still shows the backend warning", async () => {
    const none = { status: "none", status_label: "沒有演練紀錄（後端）", message: "", warnings: ["超過 48 小時沒有成功的還原演練（後端）"], finished_at: null, last_ok_at: null, items: [] };
    stubApi({ [`${P}/me`]: me("operator"), [`${P}/health`]: { ...HEALTH, restore_drill: none } });
    const { wrapper } = await mountPlatform("/health");
    const first = wrapper.get("[data-testid=health-drill]");
    expect(first.get("[data-testid=health-drill-status]").text()).toBe("沒有演練紀錄（後端）");
    expect(first.get("[data-testid=health-drill-warning]").text()).toBe("超過 48 小時沒有成功的還原演練（後端）");
    expect(first.find("[data-testid=health-drill-item]").exists()).toBe(false);
    stubApi({
      [`${P}/me`]: me("operator"),
      [`${P}/health`]: { ...HEALTH, restore_drill: { ...DRILL, status: "ok", status_label: "成功（後端）", warnings: [], items: [] } },
    });
    const second = await mountPlatform("/health");
    const drill = second.wrapper.get("[data-testid=health-drill]");
    expect(drill.get("[data-testid=health-drill-status]").text()).toBe("成功（後端）");
    expect(drill.find("[data-testid=health-drill-warning]").exists()).toBe(false);
  });
});

describe("platform entry is separate", () => {
  /** src 底下的檔案（含 .vue）以相對路徑或別名 import 的目標。 */
  function files(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
      const path = join(dir, name);
      return statSync(path).isDirectory() ? files(path) : [path];
    });
  }
  const SRC = resolve(__dirname, "..", "src");
  const PLATFORM = join(SRC, "platform");
  const IMPORT = /(?:import|export)\s[^"'`]*?from\s*["']([^"']+)["']|import\s*\(\s*["']([^"']+)["']\s*\)|import\s+["']([^"']+)["']/g;

  it("the main app never imports src/platform", () => {
    const offenders: string[] = [];
    for (const file of files(SRC).filter((f) => /\.(ts|vue)$/.test(f) && !f.startsWith(PLATFORM))) {
      for (const m of readFileSync(file, "utf8").matchAll(IMPORT)) {
        const spec = m[1] ?? m[2] ?? m[3] ?? "";
        if (spec.startsWith(".") && resolve(dirname(file), spec).startsWith(PLATFORM)) offenders.push(`${relative(SRC, file)} → ${spec}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it("the platform entry does not use the main app's stores or router", () => {
    const offenders: string[] = [];
    for (const file of files(PLATFORM)) {
      for (const m of readFileSync(file, "utf8").matchAll(IMPORT)) {
        const spec = m[1] ?? m[2] ?? m[3] ?? "";
        if (!spec.startsWith(".")) continue;
        const target = relative(SRC, resolve(dirname(file), spec));
        // api/client（一般前端的請求與 pending）也不匯入：錯誤型別與解碼改從 api/errors 匯入
        if (/^(stores|router|App|main|lib\/writeGuard|lib\/supportMode|lib\/linkToken|api\/client|api\/pending)/.test(target) || target === "ui/FormDialog.vue") offenders.push(`${relative(SRC, file)} → ${spec}`);
      }
    }
    expect(offenders).toEqual([]);
  });
});

describe("platform launch tools (T23)", () => {
  const T23_CAPS = [...ALL_CAPS, "incidents.manage", "legal.manage", "tax_id_claims.manage"];
  const admin = () => ({ ...me("admin"), capabilities: T23_CAPS });

  function incident(id: number, hoursLeft: number | null, status = "open", label = "處理中（後端）") {
    return {
      id,
      detected_at: "2026-11-20T01:00:00Z",
      aware_at: "2026-11-20T02:00:00Z",
      deadline_at: "2026-11-23T02:00:00Z",
      hours_left: hoursLeft,
      // 倒數文字與是否逾期照登後端（測試用的假文字，確認前端不自己組）
      deadline_text: hoursLeft === null ? null : hoursLeft > 0 ? `還剩 ${hoursLeft} 小時（後端）` : `已逾期 ${-hoursLeft} 小時（後端）`,
      overdue: hoursLeft !== null && hoursLeft <= 0,
      discovery: `監控發現異常大量匯出 ${id}`,
      data_categories: ["姓名", "email"],
      estimated_records: 120,
      measures: "",
      status,
      status_label: label,
      created_at: "2026-11-20T03:00:00Z",
    };
  }
  const STATUS_OPTIONS = [
    { value: "open", label: "處理中（後端）" },
    { value: "notified", label: "已通知（後端）" },
    { value: "closed", label: "已結案（後端）" },
  ];

  it("new nav entries follow capabilities", async () => {
    stubApi({ [`${P}/me`]: admin(), [`${P}/companies`]: COMPANIES });
    const { wrapper } = await mountPlatform("/companies");
    for (const name of ["incidents", "legal", "tax-id-claims"]) expect(wrapper.find(`[data-testid=platform-nav-${name}]`).exists()).toBe(true);
    for (const w of mounted.splice(0)) w.unmount();
    setOperator(null);
    stubApi({ [`${P}/me`]: me("billing"), [`${P}/companies`]: COMPANIES });
    const second = await mountPlatform("/incidents");
    // 沒有能力：導覽不顯示，直接前往也回到首頁
    expect(second.wrapper.find("[data-testid=platform-nav-incidents]").exists()).toBe(false);
    expect(second.router.currentRoute.value.name).toBe("companies");
  });

  it("incident countdown hours left", async () => {
    const fetchMock = stubApi({
      [`${P}/me`]: admin(),
      [`${P}/incidents`]: {
        items: [
          { ...incident(1, 62), companies: 2 },
          { ...incident(2, -3), companies: 0 },
          { ...incident(4, 0), companies: 0 },
          { ...incident(3, null, "closed", "已結案（後端）"), companies: 1 },
        ],
        status_options: STATUS_OPTIONS,
      },
      [`${P}/incidents/1`]: {
        ...incident(1, 62),
        companies: [{ id: CO, name: "甲商行", tax_id: "04595257" }],
        events: [
          { at: "2026-11-20T03:00:00Z", note: "建立事故紀錄", by: "陳大文" },
          { at: "2026-11-20T04:00:00Z", note: "加入受影響公司 1 家", by: null },
        ],
        status_options: STATUS_OPTIONS,
      },
      [`${P}/incidents/1/notice-drafts`]: {
        incident_id: 1,
        drafts: [{ company_id: CO, company_name: "甲商行", to: ["owner@example.com"], subject: "【星軌 ERP】個資事故通知", body: "你好：\n草稿內容（後端）" }],
      },
      [`PATCH ${P}/incidents/1`]: { result: { incident_id: 1 }, replayed: false },
    });
    const { wrapper, router } = await mountPlatform("/incidents");
    // 72 小時倒數照後端的 hours_left；逾時標紅；已結案不顯示倒數；狀態名稱照登
    expect(wrapper.get("[data-testid=incident-hours-1]").text()).toBe("還剩 62 小時（後端）");
    expect(wrapper.get("[data-testid=incident-hours-1]").classes()).not.toContain("pf-countdown--over");
    const over = wrapper.get("[data-testid=incident-hours-2]");
    expect(over.text()).toBe("已逾期 3 小時（後端）");
    expect(over.classes()).toContain("pf-countdown--over");
    // hours_left 0：期限已過（後端的 overdue）
    expect(wrapper.get("[data-testid=incident-hours-4]").classes()).toContain("pf-countdown--over");
    expect(wrapper.find("[data-testid=incident-hours-3]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=incident-row-3]").text()).toContain("已結案（後端）");

    await wrapper.get("[data-testid=incident-link-1]").trigger("click");
    await settle();
    expect(router.currentRoute.value.name).toBe("incident");
    expect(wrapper.get("[data-testid=incident-countdown]").text()).toContain("還剩 62 小時（後端）");
    expect(wrapper.findAll("[data-testid=incident-event]").map((e) => e.text())).toEqual([
      expect.stringContaining("建立事故紀錄"),
      expect.stringContaining("加入受影響公司 1 家"),
    ]);
    expect(wrapper.get("[data-testid=incident-companies]").text()).toContain("甲商行");

    // 草稿照登後端（由人確認後自行寄出）
    click(wrapper, "[data-testid=incident-drafts]");
    await settle();
    expect((wrapper.get("[data-testid=incident-draft-body]").element as HTMLTextAreaElement).value).toBe("你好：\n草稿內容（後端）");

    // 狀態選項照登後端；只送改了的欄位，帶 csrf 與 Idempotency-Key
    expect(wrapper.findAll("[data-testid=incident-edit-status] option").map((o) => o.text())).toEqual(STATUS_OPTIONS.map((o) => o.label));
    await wrapper.get("[data-testid=incident-edit-status]").setValue("notified");
    await wrapper.get("[data-testid=incident-edit]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, `${P}/incidents/1`, "PATCH");
    expect(bodyOf(patch)).toEqual({ status: "notified" });
    expect(header(patch, "X-CSRF-Token")).toBe("csrf-platform");
    expect(header(patch, "Idempotency-Key")).toBeTruthy();
  });

  it("incident create sends Taipei times regardless of the browser time zone", async () => {
    const zone = process.env.TZ;
    // 瀏覽器在紐約：輸入的時間照樣是臺北時間
    process.env.TZ = "America/New_York";
    try {
      expect(new Date("2026-11-20T10:00").getTimezoneOffset()).not.toBe(-480);
    const fetchMock = stubApi({
      [`${P}/me`]: admin(),
      [`${P}/incidents`]: { items: [], status_options: STATUS_OPTIONS },
      [`POST ${P}/incidents`]: { result: { incident_id: 9 }, replayed: false },
      [`${P}/incidents/9`]: { ...incident(9, 70), companies: [], events: [], status_options: STATUS_OPTIONS },
    });
    const { wrapper, router } = await mountPlatform("/incidents");
    click(wrapper, "[data-testid=incidents-new]");
    await settle();
    await typeInto("[data-testid=incident-detected]", "2026-11-20T09:00");
    await typeInto("[data-testid=incident-aware]", "2026-11-20T10:00");
    await typeInto("[data-testid=incident-discovery]", "客服回報收到可疑信件");
    await typeInto("[data-testid=incident-categories]", "姓名、email");
    await typeInto("[data-testid=incident-records]", "30");
    inBody<HTMLButtonElement>("[data-testid=incident-submit]").click();
    await settle();
    const body = bodyOf(callsTo(fetchMock, `${P}/incidents`)[0]);
    expect(body.detected_at).toBe("2026-11-20T09:00:00+08:00");
    expect(body.aware_at).toBe("2026-11-20T10:00:00+08:00");
    expect(body).toMatchObject({ discovery: "客服回報收到可疑信件", data_categories: ["姓名", "email"], estimated_records: 30 });
    expect(router.currentRoute.value.fullPath).toBe("/incidents/9");
    } finally {
      if (zone === undefined) delete process.env.TZ;
      else process.env.TZ = zone;
    }
  });

  it("legal publish is immutable after publish", async () => {
    let published = false;
    let publishCalls = 0;
    const docs = () => ({
      documents: published
        ? [{ kind: "terms", label: "服務條款（後端）", version: 2, effective_at: "2026-11-21T00:00:00Z", material_change: true, summary: "新增保存期限（後端）", published_at: "2026-11-21T00:00:00Z", current: true, acceptances: 0 }]
        : [],
      kinds: [
        { value: "terms", label: "服務條款（後端）" },
        { value: "privacy", label: "隱私權政策（後端）" },
      ],
    });
    const fetchMock = stubApi({
      [`${P}/me`]: admin(),
      [`${P}/legal`]: () => json(200, docs()),
      [`POST ${P}/legal`]: () => {
        publishCalls += 1;
        if (publishCalls === 1) return json(422, { error: { code: "summary_required", message: "重大變更要附差異摘要（後端）" } });
        if (publishCalls === 2) return json(401, { error: { code: "platform_reauth_required", message: "這項操作需要再次輸入兩步驟驗證碼（後端）" } });
        published = true;
        return json(200, { result: { kind: "terms", version: 2 }, replayed: false });
      },
      [`POST ${P}/auth/reauth`]: { reauth_until: "2026-11-21T00:05:00Z" },
      [`${P}/legal/terms/2`]: {
        kind: "terms",
        label: "服務條款（後端）",
        version: 2,
        effective_at: "2026-11-21T00:00:00Z",
        content_md: "# 第一條\n\n**新內容** <b>不是標籤</b>",
        material_change: true,
        summary: "新增保存期限（後端）",
        published_at: "2026-11-21T00:00:00Z",
      },
    });
    const { wrapper } = await mountPlatform("/legal");
    expect(wrapper.find("[data-testid=legal-empty]").exists()).toBe(true);
    await wrapper.get("[data-testid=legal-content]").setValue("# 第一條\n\n**新內容** <b>不是標籤</b>");
    // Markdown 預覽：只以文字呈現，HTML 不會變成元素
    click(wrapper, "[data-testid=legal-preview-toggle]");
    await settle();
    const preview = wrapper.get("[data-testid=legal-preview]");
    expect(preview.get("h2").text()).toBe("第一條");
    expect(preview.find("b").exists()).toBe(false);
    expect(preview.text()).toContain("<b>不是標籤</b>");

    await wrapper.get("[data-testid=legal-material]").setValue(true);
    await wrapper.get("[data-testid=legal-effective]").setValue("2026-12-01T00:00");
    await wrapper.get("[data-testid=legal-form]").trigger("submit");
    await settle();
    // 發布前先確認（重述種類、生效時間與重大變更）；取消不送出
    expect(inBody("[data-testid=legal-confirm]").textContent).toContain("服務條款（後端）");
    expect(inBody("[data-testid=legal-confirm]").textContent).toContain("2026/12/01 00:00（臺北時間）起生效");
    expect(inBody("[data-testid=legal-confirm-material]").textContent).toContain("重大變更");
    inBody<HTMLButtonElement>("[data-testid=legal-confirm-cancel]").click();
    await settle();
    expect(callsTo(fetchMock, `${P}/legal`)).toHaveLength(0);
    await wrapper.get("[data-testid=legal-form]").trigger("submit");
    await settle();
    inBody<HTMLButtonElement>("[data-testid=legal-confirm-submit]").click();
    await settle();
    expect(wrapper.get("[data-testid=legal-form-error]").text()).toBe("重大變更要附差異摘要（後端）");

    await wrapper.get("[data-testid=legal-summary]").setValue("新增保存期限（後端）");
    await wrapper.get("[data-testid=legal-form]").trigger("submit");
    await settle();
    inBody<HTMLButtonElement>("[data-testid=legal-confirm-submit]").click();
    await settle();
    // 發布需要重新驗證：通過後以同一把 key 重送
    await typeInto("[data-testid=reauth-code]", "654321");
    inBody<HTMLButtonElement>("[data-testid=reauth-submit]").click();
    await settle();
    await waitFor(() => wrapper.find("[data-testid=legal-done]").exists());
    const posts = callsTo(fetchMock, `${P}/legal`);
    expect(posts).toHaveLength(3);
    expect(bodyOf(posts[2])).toEqual({
      kind: "terms",
      content_md: "# 第一條\n\n**新內容** <b>不是標籤</b>",
      material_change: true,
      effective_at: "2026-12-01T00:00:00+08:00",
      summary: "新增保存期限（後端）",
    });
    expect(header(posts[2], "Idempotency-Key")).toBe(header(posts[1], "Idempotency-Key"));
    expect(wrapper.get("[data-testid=legal-done]").text()).toContain("服務條款（後端）第 2 版");

    // 發布後：表單清空，剛發布的版本以唯讀顯示（沒有可編輯的欄位，也沒有修改的操作）
    expect((wrapper.get("[data-testid=legal-content]").element as HTMLTextAreaElement).value).toBe("");
    const view = wrapper.get("[data-testid=legal-view]");
    expect(view.get("[data-testid=legal-view-readonly]").text()).toContain("唯讀");
    expect(view.find("textarea").exists()).toBe(false);
    expect(view.find("input").exists()).toBe(false);
    expect(view.findAll("button").map((b) => b.text())).toEqual(["關閉"]);
    expect(view.get("h2").text()).toContain("服務條款（後端）第 2 版");
    expect(view.text()).toContain("新增保存期限（後端）");
    expect(view.find("b").exists()).toBe(false);
    expect(wrapper.get("[data-testid=legal-row-terms-2]").text()).toContain("目前版本");
    expect(fetchMock.mock.calls.some((c) => ((c[1] as RequestInit | undefined)?.method ?? "GET") === "PATCH")).toBe(false);
  });

  it("tax id claims retry when the default filter load fails", async () => {
    let fail = true;
    const view = { items: [], status_options: [{ value: "open", label: "處理中（後端）" }], default_status: "open" };
    const fetchMock = stubApi({
      [`${P}/me`]: admin(),
      [`${P}/tax-id-claims`]: () => (fail ? json(503, { error: { code: "unavailable", message: "暫時讀不到（後端）" } }) : json(200, view)),
      [`${P}/tax-id-claims?status=open`]: view,
    });
    const { wrapper } = await mountPlatform("/tax-id-claims");
    expect(wrapper.get("[data-testid=claims-error]").text()).toBe("暫時讀不到（後端）");
    // 預設篩選還沒取得：篩選不能選，但可以重新讀取
    expect((wrapper.get("[data-testid=claims-status]").element as HTMLSelectElement).disabled).toBe(true);
    fail = false;
    await wrapper.get("[data-testid=claims-retry]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=claims-error]").exists()).toBe(false);
    expect((wrapper.get("[data-testid=claims-status]").element as HTMLSelectElement).disabled).toBe(false);
    expect((wrapper.get("[data-testid=claims-status]").element as HTMLSelectElement).value).toBe("open");
    expect(callsTo(fetchMock, `${P}/tax-id-claims?status=open`, "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=claims-empty]").exists()).toBe(true);
  });

  it("tax id release needs reauth and the tax id again", async () => {
    let released = false;
    const claim = {
      id: 5,
      tax_id: "04595257",
      note: "登記負責人：王小明",
      status: "open",
      status_label: "處理中（後端）",
      created_at: "2026-11-20T00:00:00Z",
      decided_at: null,
      claimant_email: "real@example.com",
      holder: { company_id: CO, name: "甲商行", created_at: "2026-11-01T00:00:00Z", subscription_status: "trialing", subscription_status_label: "試用中（後端）", paid: false },
      can_decide: true,
    };
    const decided = { ...claim, id: 6, status: "released", status_label: "已釋出（後端）", can_decide: false };
    let releaseCalls = 0;
    const fetchMock = stubApi({
      [`${P}/me`]: admin(),
      [`${P}/tax-id-claims`]: { items: [claim, decided], status_options: [{ value: "open", label: "處理中（後端）" }], default_status: "open" },
      // 預設篩選由後端給（default_status），操作依 can_decide 顯示
      [`${P}/tax-id-claims?status=open`]: () =>
        json(200, { items: released ? [decided] : [claim, decided], status_options: [{ value: "open", label: "處理中（後端）" }], default_status: "open" }),
      [`POST ${P}/tax-id-claims/5/release`]: () => {
        releaseCalls += 1;
        if (releaseCalls === 1) return json(401, { error: { code: "platform_reauth_required", message: "這項操作需要再次輸入兩步驟驗證碼（後端）" } });
        released = true;
        return json(200, { result: { claim_id: 5 }, replayed: false });
      },
      [`POST ${P}/auth/reauth`]: { reauth_until: "2026-11-21T00:05:00Z" },
    });
    const { wrapper } = await mountPlatform("/tax-id-claims");
    const row = wrapper.get("[data-testid=claim-row-5]");
    expect(row.text()).toContain("試用中（後端）");
    expect(row.text()).toContain("real@example.com");
    // 預設只看處理中的申請（狀態放在查詢字串）
    expect(callsTo(fetchMock, `${P}/tax-id-claims?status=open`, "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=claim-release-6]").exists()).toBe(false);

    click(wrapper, "[data-testid=claim-release-5]");
    await settle();
    expect(inBody("[data-testid=claim-release-warning]").textContent).toContain("90 天後刪除");
    // 統一編號不符：不送出
    await typeInto("[data-testid=claim-confirm-tax]", "04595258");
    inBody<HTMLButtonElement>("[data-testid=claim-action-submit]").click();
    await settle();
    expect(callsTo(fetchMock, `${P}/tax-id-claims/5/release`)).toHaveLength(0);

    await typeInto("[data-testid=claim-confirm-tax]", "04595257");
    inBody<HTMLButtonElement>("[data-testid=claim-action-submit]").click();
    await settle();
    await typeInto("[data-testid=reauth-code]", "123456");
    inBody<HTMLButtonElement>("[data-testid=reauth-submit]").click();
    await settle();
    await waitFor(() => wrapper.find("[data-testid=claims-done]").exists());
    const calls = callsTo(fetchMock, `${P}/tax-id-claims/5/release`);
    expect(calls).toHaveLength(2);
    expect(bodyOf(calls[1])).toEqual({ confirm_tax_id: "04595257" });
    expect(header(calls[1], "Idempotency-Key")).toBe(header(calls[0], "Idempotency-Key"));
    expect(wrapper.get("[data-testid=claims-done]").text()).toContain("04595257");
  });
});
