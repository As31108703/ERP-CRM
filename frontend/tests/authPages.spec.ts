import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSession, getSessionId } from "../src/api/client";
import { captureLinkToken, holdLinkToken, peekLinkToken } from "../src/lib/linkToken";
import { useAuthStore } from "../src/stores/auth";
import {
  account,
  bodyOf,
  C1,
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

const TOKEN = "a".repeat(64);
const NOT_LOGGED_IN = () => json(401, { error: { code: "auth_required", message: "請先登入" } });

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  document.body.innerHTML = "";
});

describe("login page", () => {
  it("login handles throttle and totp", async () => {
    const replies = [
      json(429, { error: { code: "login_throttled", message: "嘗試次數過多，請稍候再試", retry_after_ms: 30000 } }),
      json(401, { error: { code: "totp_required", message: "請輸入兩步驟驗證碼" } }),
      json(200, session()),
    ];
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/login": () => replies.shift(),
      "/api/v1/workspace/view": prodView(),
    });
    const { wrapper, router } = await mountApp("/login?redirect=/account");
    await wrapper.get("[data-testid=login-email]").setValue("boss@example.com");
    await wrapper.get("[data-testid=login-password]").setValue("correct horse battery");
    expect(wrapper.find("[data-testid=login-totp]").exists()).toBe(false);

    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=login-error]").text()).toContain("30 秒");
    expect(wrapper.get("[data-testid=login-submit]").attributes("disabled")).toBeDefined();
    vi.advanceTimersByTime(1000);
    await settle();
    expect(wrapper.get("[data-testid=login-error]").text()).toContain("29 秒");
    vi.advanceTimersByTime(29000);
    await settle();
    vi.useRealTimers();
    expect(wrapper.find("[data-testid=login-error]").exists()).toBe(false);

    await wrapper.get("form").trigger("submit");
    await settle();
    const totp = wrapper.get("[data-testid=login-totp]");
    expect(wrapper.find("[data-testid=login-error]").exists()).toBe(false);
    await totp.setValue("123456");
    await wrapper.get("form").trigger("submit");
    await settle();
    await settle();

    const logins = callsTo(fetchMock, "/api/v1/auth/login");
    expect(logins).toHaveLength(3);
    expect(bodyOf(logins[1])).toEqual({ email: "boss@example.com", password: "correct horse battery" });
    expect(bodyOf(logins[2])).toEqual({ email: "boss@example.com", password: "correct horse battery", totp: "123456" });
    expect(router.currentRoute.value.path).toBe("/account");
    expect(useAuthStore().account?.email).toBe("boss@example.com");
    expect(getSession().csrf).toBe("csrf-1");
  });

  it("wrong password shows a generic message and stays on the page", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/login": () => json(401, { error: { code: "login_failed", message: "帳號或密碼錯誤" } }),
    });
    const { wrapper, router } = await mountApp("/login");
    await wrapper.get("[data-testid=login-email]").setValue("a@example.com");
    await wrapper.get("[data-testid=login-password]").setValue("x");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=login-error]").text()).toContain("帳號或密碼錯誤");
    expect(router.currentRoute.value.name).toBe("login");
    // login_failed 不是登出，不會顯示「登入已失效」
    expect(wrapper.find("[data-testid=login-expired]").exists()).toBe(false);
  });

  it("self-hosted hides the register entry", async () => {
    stubApi({ "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" }, "/api/v1/auth/me": NOT_LOGGED_IN });
    const { wrapper, router } = await mountApp("/login");
    expect(wrapper.find("[data-testid=register-link]").exists()).toBe(false);
    await router.push("/register");
    await settle();
    expect(wrapper.find("[data-testid=register-closed]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=register-submit]").exists()).toBe(false);
  });
});

describe("register page", () => {
  it("register always shows sent", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/register": () => json(202, { status: "sent" }),
    });
    const { wrapper } = await mountApp("/login");
    expect(wrapper.find("[data-testid=register-link]").exists()).toBe(true);
    await wrapper.get("[data-testid=register-link]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=register-email]").setValue("new@example.com");
    await wrapper.get("[data-testid=register-name]").setValue("陳小華");
    // 太短的密碼先在前端擋下
    await wrapper.get("[data-testid=register-password]").setValue("short");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=register-error]").text()).toContain("12 個字元");
    expect(callsTo(fetchMock, "/api/v1/auth/register")).toHaveLength(0);

    await wrapper.get("[data-testid=register-password]").setValue("一句好記又夠長的密碼喔對吧");
    await wrapper.get("form").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/auth/register");
    expect(bodyOf(call)).toEqual({ email: "new@example.com", password: "一句好記又夠長的密碼喔對吧", display_name: "陳小華" });
    expect(wrapper.get("[data-testid=register-sent]").text()).toContain("new@example.com");
    expect(wrapper.find("form").exists()).toBe(false);
  });
});

describe("email links", () => {
  it("captures the token from the fragment and clears it from the address", () => {
    window.history.replaceState(null, "", `/verify#token=${TOKEN}`);
    expect(captureLinkToken()).toBe("verify");
    expect(peekLinkToken("verify")).toBe(TOKEN);
    expect(window.location.pathname).toBe("/");
    expect(window.location.hash).toBe("#/verify");
    expect(window.location.href).not.toContain(TOKEN);

    window.history.replaceState(null, "", "/overview");
    expect(captureLinkToken()).toBeNull();
    expect(window.location.pathname).toBe("/overview");
  });

  it("verify posts the token and shows the result", async () => {
    holdLinkToken("verify", TOKEN);
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/verify": { status: "verified" },
    });
    const { wrapper } = await mountApp("/verify");
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/verify")[0])).toEqual({ token: TOKEN });
    expect(wrapper.get("[data-testid=verify-done]").text()).toContain("驗證完成");
    expect(peekLinkToken("verify")).toBeNull();
  });

  it("expired verify link explains what to do", async () => {
    holdLinkToken("verify", TOKEN);
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/verify": () => json(410, { error: { code: "token_invalid", message: "連結已失效，請重新申請" } }),
    });
    const { wrapper } = await mountApp("/verify");
    expect(wrapper.get("[data-testid=verify-error]").text()).toContain("已失效");
  });

  it("reset password sends the token and new password", async () => {
    holdLinkToken("reset-password", TOKEN);
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/password/reset": { status: "reset" },
    });
    const { wrapper } = await mountApp("/reset-password");
    await wrapper.get("[data-testid=reset-password]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.get("[data-testid=reset-confirm]").setValue("新的密碼要夠長才比較安全喔不一樣");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=reset-error]").text()).toContain("不一樣");
    await wrapper.get("[data-testid=reset-confirm]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/password/reset")[0])).toEqual({ token: TOKEN, password: "新的密碼要夠長才比較安全喔" });
    expect(wrapper.get("[data-testid=reset-done]").text()).toContain("重新登入");
  });

  it("forgot password always shows sent", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/password/forgot": () => json(202, { status: "sent" }),
    });
    const { wrapper } = await mountApp("/forgot-password");
    await wrapper.get("[data-testid=forgot-email]").setValue("who@example.com");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=forgot-sent]").text()).toContain("如果這個 email 有帳號");
  });
});

describe("accept invite", () => {
  it("logged in: accepts, refreshes companies and enters the company", async () => {
    holdLinkToken("accept-invite", TOKEN);
    let joined = false;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        json(200, joined ? session({ csrf: "csrf-new" }) : session({ companies: [], active_company_id: null })),
      "POST /api/v1/company/invitations/accept": () => {
        joined = true;
        return json(200, { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail" }, roles: ["sales"], csrf: "csrf-new" });
      },
      "/api/v1/workspace/view": prodView(C1, "csrf-new"),
    });
    const { wrapper, router } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-accept]").trigger("click");
    await settle();
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/company/invitations/accept");
    expect(bodyOf(call)).toEqual({ token: TOKEN });
    expect(header(call, "x-csrf-token")).toBe("csrf-1");
    expect(useAuthStore().activeCompanyId).toBe(C1);
    expect(getSession().csrf).toBe("csrf-new");
    // 進入公司首頁（工作總覽是延遲載入的大型頁面，等它載入完成）
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
    expect(peekLinkToken("accept-invite")).toBeNull();
  });

  it("logged in with another email: explains the mismatch", async () => {
    holdLinkToken("accept-invite", TOKEN);
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "POST /api/v1/company/invitations/accept": () =>
        json(403, { error: { code: "invitation_email_mismatch", message: "這份邀請寄給另一個 email，請以受邀的 email 登入" } }),
    });
    const { wrapper } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-accept]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=invite-error]").text()).toContain("另一個 email");
    expect(wrapper.find("[data-testid=invite-switch-account]").exists()).toBe(true);
    // 邀請沒有被用掉，換帳號登入後還能接受
    expect(peekLinkToken("accept-invite")).toBe(TOKEN);
  });

  it("expired invitation", async () => {
    holdLinkToken("accept-invite", TOKEN);
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "POST /api/v1/company/invitations/accept": () =>
        json(410, { error: { code: "token_invalid", message: "連結已失效，請重新申請" } }),
    });
    const { wrapper } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-accept]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=invite-invalid]").text()).toContain("已失效");
  });

  it("not logged in: signup, or log in when the account already exists", async () => {
    holdLinkToken("accept-invite", TOKEN);
    const replies = [
      json(409, { error: { code: "account_exists", message: "這個 email 已經有帳號，請先登入再接受邀請" } }),
    ];
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/company/invitations/signup": () => replies.shift(),
    });
    const { wrapper, router } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-name]").setValue("陳小華");
    await wrapper.get("[data-testid=invite-password]").setValue("我是新來的同仁這是長密碼");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/invitations/signup")[0])).toEqual({
      token: TOKEN,
      password: "我是新來的同仁這是長密碼",
      display_name: "陳小華",
    });
    expect(wrapper.get("[data-testid=invite-error]").text()).toContain("已經有帳號");
    expect(wrapper.find("form").exists()).toBe(false);
    await wrapper.get("[data-testid=invite-login]").trigger("click");
    await settle();
    expect(router.currentRoute.value.name).toBe("login");
    expect(router.currentRoute.value.query.redirect).toBe("/accept-invite");
    expect(peekLinkToken("accept-invite")).toBe(TOKEN);
  });

  it("not logged in: signup logs in and joins", async () => {
    holdLinkToken("accept-invite", TOKEN);
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/company/invitations/signup": session({ account: account({ email: "new@example.com" }), csrf: "csrf-s" }),
      "/api/v1/workspace/view": prodView(),
    });
    const { wrapper, router } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-name]").setValue("陳小華");
    await wrapper.get("[data-testid=invite-password]").setValue("我是新來的同仁這是長密碼");
    await wrapper.get("form").trigger("submit");
    await settle();
    await settle();
    expect(useAuthStore().account?.email).toBe("new@example.com");
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
    expect(getSession().csrf).toBe("csrf-view");
  });
});

describe("account settings", () => {
  async function mountAccount(routes: Record<string, unknown>, over: Record<string, unknown> = {}) {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(over),
      ...routes,
    });
    const mounted = await mountApp("/account");
    return { ...mounted, fetchMock };
  }

  it("totp setup shows backup codes once", async () => {
    const codes = Array.from({ length: 10 }, (_, i) => `abcd${i}-efgh${i}`);
    const { wrapper, fetchMock } = await mountAccount({
      "POST /api/v1/auth/totp/setup": { secret_uri: "otpauth://totp/ERP:boss%40example.com?secret=JBSWY3DPEHPK3PXP&issuer=ERP" },
      "POST /api/v1/auth/totp/enable": { backup_codes: codes },
    });
    const section = () => wrapper.get("[data-testid=totp-section]");
    await section().get("[data-testid=totp-password]").setValue("my current password");
    await section().get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/totp/setup")[0])).toEqual({ password: "my current password" });
    const qr = section().get("[data-testid=totp-qr]");
    expect(qr.attributes("src")).toMatch(/^data:image\/svg\+xml/);
    expect(section().get("[data-testid=totp-secret]").text()).toBe("JBSWY3DPEHPK3PXP");

    await section().get("[data-testid=totp-code]").setValue("123456");
    await section().get("form").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/totp/enable")[0])).toEqual({ password: "my current password", code: "123456" });
    const shown = section().get("[data-testid=backup-codes]");
    for (const code of codes) expect(shown.text()).toContain(code);
    expect(section().text()).toContain("只會顯示這一次");

    await section().get("[data-testid=backup-done]").trigger("click");
    await settle();
    expect(section().find("[data-testid=backup-codes]").exists()).toBe(false);
    expect(wrapper.text()).not.toContain(codes[0]);
    expect(section().find("[data-testid=totp-disable]").exists()).toBe(true);
    expect(useAuthStore().account?.totp_enabled).toBe(true);
  });

  it("wrong current password is a re-auth failure, not a logout", async () => {
    const { wrapper, router } = await mountAccount({
      "POST /api/v1/auth/password/change": () => json(401, { error: { code: "login_failed", message: "帳號或密碼錯誤" } }),
    });
    await wrapper.get("[data-testid=pw-current]").setValue("wrong");
    await wrapper.get("[data-testid=pw-next]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.get("[data-testid=pw-confirm]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.findAll("form")[0].trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=pw-error]").text()).toContain("5 次");
    expect(router.currentRoute.value.name).toBe("account");
    expect(useAuthStore().isAuthenticated).toBe(true);
  });

  it("change password uses the new csrf", async () => {
    const { wrapper, fetchMock } = await mountAccount({
      "POST /api/v1/auth/password/change": { status: "changed", csrf: "csrf-rotated" },
    });
    await wrapper.get("[data-testid=pw-current]").setValue("old password here");
    await wrapper.get("[data-testid=pw-next]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.get("[data-testid=pw-confirm]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.findAll("form")[0].trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/auth/password/change")[0])).toEqual({
      current: "old password here",
      password: "新的密碼要夠長才比較安全喔",
    });
    expect(wrapper.find("[data-testid=pw-done]").exists()).toBe(true);
    expect(getSession().csrf).toBe("csrf-rotated");
  });

  it("change password stores new session id", async () => {
    const { wrapper } = await mountAccount({
      "POST /api/v1/auth/password/change": { status: "changed", csrf: "csrf-rotated", session_id: "s-new" },
    });
    await wrapper.get("[data-testid=pw-current]").setValue("old password here");
    await wrapper.get("[data-testid=pw-next]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.get("[data-testid=pw-confirm]").setValue("新的密碼要夠長才比較安全喔");
    await wrapper.findAll("form")[0].trigger("submit");
    await settle();
    expect(wrapper.find("[data-testid=pw-done]").exists()).toBe(true);
    expect(getSession().csrf).toBe("csrf-rotated");
    expect(getSessionId()).toBe("s-new");
  });

  it("logout all devices returns to login", async () => {
    const { wrapper, router, fetchMock } = await mountAccount({
      "POST /api/v1/auth/logout-all": { status: "ok" },
      "POST /api/v1/auth/logout": { status: "logged_out" },
    });
    await wrapper.get("[data-testid=logout-all]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/auth/logout-all")).toHaveLength(1);
    expect(callsTo(fetchMock, "/api/v1/auth/logout")).toHaveLength(1);
    expect(router.currentRoute.value.name).toBe("login");
    expect(useAuthStore().isAuthenticated).toBe(false);
  });
  it("edits the display name", async () => {
    const { wrapper, fetchMock } = await mountAccount({
      "PATCH /api/v1/auth/me": (_url: string, init: RequestInit) => {
        const name = (JSON.parse(String(init.body)) as { display_name: string }).display_name;
        return json(200, session({ account: account({ display_name: name.trim() }) }));
      },
    });
    expect(wrapper.get("[data-testid=account-name]").text()).toBe("王小明");
    await wrapper.get("[data-testid=name-edit]").trigger("click");
    await wrapper.get("[data-testid=name-input]").setValue(" 陳大文 ");
    await wrapper.get("[data-testid=name-form]").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/auth/me", "PATCH");
    expect(bodyOf(call)).toEqual({ display_name: "陳大文" });
    expect(header(call, "x-csrf-token")).toBe("csrf-1");
    expect(wrapper.get("[data-testid=account-name]").text()).toBe("陳大文");
    expect(wrapper.get("[data-testid=name-done]").text()).toContain("名字已更新");
    expect(useAuthStore().account?.display_name).toBe("陳大文");
  });

  it("display name errors are explained and keep the old name", async () => {
    const { wrapper, fetchMock } = await mountAccount({
      "PATCH /api/v1/auth/me": () =>
        json(422, { error: { code: "payload_invalid", message: "名稱需為 1 到 100 個字元，不可含控制字元" } }),
    });
    await wrapper.get("[data-testid=name-edit]").trigger("click");
    await wrapper.get("[data-testid=name-input]").setValue("   ");
    await wrapper.get("[data-testid=name-form]").trigger("submit");
    await settle();
    // 空白名字在前端就擋下，不送出
    expect(callsTo(fetchMock, "/api/v1/auth/me", "PATCH")).toHaveLength(0);
    expect(wrapper.get("[data-testid=name-error]").text()).toContain("請填寫名字");
    await wrapper.get("[data-testid=name-input]").setValue("新名字");
    await wrapper.get("[data-testid=name-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=name-error]").text()).toContain("1 到 100 個字元");
    expect(useAuthStore().account?.display_name).toBe("王小明");
  });
});

describe("review fixes", () => {
  it("redirect to another site is ignored after login", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/login": session({ companies: [], active_company_id: null }),
    });
    const { wrapper, router } = await mountApp("/login?redirect=//evil.com");
    await wrapper.get("[data-testid=login-email]").setValue("boss@example.com");
    await wrapper.get("[data-testid=login-password]").setValue("correct horse battery");
    await wrapper.get("form").trigger("submit");
    await settle();
    expect(router.currentRoute.value.fullPath).not.toContain("evil");
    expect(router.currentRoute.value.name).toBe("company-create");
  });

  it("verify keeps the token after a temporary error so the user can retry", async () => {
    holdLinkToken("verify", TOKEN);
    const replies = [
      json(429, { error: { code: "rate_limit", message: "操作較密集，請稍候再試", retry_after_ms: 2000 } }),
      json(200, { status: "verified" }),
    ];
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NOT_LOGGED_IN,
      "POST /api/v1/auth/verify": () => replies.shift(),
    });
    const { wrapper } = await mountApp("/verify");
    expect(wrapper.get("[data-testid=verify-error]").text()).toContain("2 秒");
    expect(peekLinkToken("verify")).toBe(TOKEN);
    await wrapper.get("[data-testid=verify-retry]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/auth/verify")).toHaveLength(2);
    expect(wrapper.find("[data-testid=verify-done]").exists()).toBe(true);
    expect(peekLinkToken("verify")).toBeNull();
  });

  it("accept succeeds but the follow-up me() fails: still enters the company", async () => {
    holdLinkToken("accept-invite", TOKEN);
    let accepted = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        accepted
          ? json(503, { error: { code: "unavailable", message: "暫時無法服務" } })
          : json(200, session({ companies: [], active_company_id: null })),
      "POST /api/v1/company/invitations/accept": () => {
        accepted = true;
        return json(200, { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail" }, roles: ["sales"], csrf: "csrf-new" });
      },
      "/api/v1/workspace/view": prodView(C1, "csrf-new"),
    });
    const { wrapper, router } = await mountApp("/accept-invite");
    await wrapper.get("[data-testid=invite-accept]").trigger("click");
    await settle();
    const auth = useAuthStore();
    expect(auth.companies.map((c) => c.id)).toEqual([C1]);
    expect(auth.activeCompanyId).toBe(C1);
    expect(getSession().csrf).toBe("csrf-new");
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
    expect(peekLinkToken("accept-invite")).toBeNull();
  });

  it("logout-all says it includes this device", async () => {
    stubApi({ "/api/health": PROD_HEALTH, "/api/v1/auth/me": session() });
    const { wrapper } = await mountApp("/account");
    expect(wrapper.get("[data-testid=logout-all]").text()).toContain("包括這台");
  });
});

