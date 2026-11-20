import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, C1, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { roleView } from "./prodHarness";
import { setSupportGrant } from "../src/api/client";
import { captureSupportToken, clearSupportToken, peekSupportToken, readSupport, saveSupport } from "../src/lib/supportMode";

/** 以正式的入口（網址的 support_token）放入等待確認的權杖。 */
function holdSupportToken(token: string): void {
  captureSupportToken({ pathname: "/", search: `?support_token=${token}`, hash: "" } as Location, { replaceState: () => {} } as unknown as History);
}
import { SUPPORT_WRITE_BLOCKED } from "../src/lib/writeGuard";
import FormDialog from "../src/ui/FormDialog.vue";
import "../src/modules/support/production/SupportGrantsPage.vue";
import "../src/modules/support/production/SupportEntryPage.vue";

beforeEach(() => {
  resetClient();
  setSupportGrant(null);
  clearSupportToken();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const EXPLAIN = "平台支援人員可以查看您公司的資料畫面（後端）；{hours} 小時後自動失效。";
const GRANTS = {
  explain: EXPLAIN,
  hours_options: [1, 24, 72].map((h) => ({ value: h, label: `${h} 小時（後端）`, explain: EXPLAIN.replace("{hours}", String(h)) })),
  grants: [
    { id: 3, hours: 24, operator_name: "陳大文", starts_at: "2026-11-20T01:00:00Z", expires_at: "2026-11-21T01:00:00Z", status: "active", status_label: "有效（後端）" },
    { id: 2, hours: 1, operator_name: null, starts_at: "2026-11-10T01:00:00Z", expires_at: "2026-11-10T02:00:00Z", status: "expired", status_label: "已到期（後端）" },
  ],
};

function ownerView() {
  const v = roleView("owner");
  return { ...v, permissions: [...v.permissions, "billing:manage", "company:export", "support:grant"] };
}

const SUPPORT_INFO = {
  grant_id: 3,
  company_id: C1,
  company_name: "好客商行",
  operator_name: "陳大文",
  expires_at: "2026-11-21T01:00:00Z",
  role: "platform_support",
  role_label: "平台支援人員",
  permissions: ["company:read", "crm:read"],
};

function supportView() {
  return { ...roleView("sales"), roles: ["platform_support"], role_labels: ["平台支援人員"], permissions: ["company:read", "crm:read"], csrf: "" };
}

describe("support grants page", () => {
  it("grant explain text and hours options", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": ownerView(),
      "/api/v1/company/support-grants": GRANTS,
      "POST /api/v1/company/support-grants": () => json(200, { result: "4", replayed: false }),
      "POST /api/v1/company/support-grants/3/revoke": () => json(200, { result: "3", replayed: false }),
    });
    const { wrapper } = await mountApp("/company/support");
    expect(wrapper.find("[data-testid=page-support-grants]").exists()).toBe(true);
    // 時長選項與說明都照登後端
    expect(wrapper.findAll("[data-testid^=support-hours-]").map((o) => o.text())).toEqual(["1 小時（後端）", "24 小時（後端）", "72 小時（後端）"]);
    expect(wrapper.get("[data-testid=support-explain]").text()).toBe(EXPLAIN.replace("{hours}", "1"));
    await wrapper.get("[data-testid=support-hours-72] input").setValue(true);
    expect(wrapper.get("[data-testid=support-explain]").text()).toBe(EXPLAIN.replace("{hours}", "72"));
    // 目前與過去的授權
    expect(wrapper.get("[data-testid=support-grant-3]").text()).toContain("有效（後端）");
    expect(wrapper.get("[data-testid=support-grant-3]").text()).toContain("指定 陳大文");
    expect(wrapper.get("[data-testid=support-grant-2]").text()).toContain("已到期（後端）");
    expect(wrapper.find("[data-testid=support-revoke-2]").exists()).toBe(false);

    // 指定人員收在「進階」裡，預設收合
    const advanced = wrapper.get("[data-testid=support-advanced]");
    expect(advanced.element.tagName).toBe("DETAILS");
    expect((advanced.element as HTMLDetailsElement).open).toBe(false);
    // 格式不對：不送出，就地說明
    await wrapper.get("[data-testid=support-operator]").setValue("王小明");
    await wrapper.get("[data-testid=support-submit]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company/support-grants")).toHaveLength(0);
    expect(wrapper.get("[data-testid=support-operator-error]").text()).toContain("格式不對");
    expect(wrapper.get("[data-testid=support-operator]").attributes("aria-invalid")).toBe("true");
    await wrapper.get("[data-testid=support-operator]").setValue(" 0b6f0c1e-1111-4111-8111-111111111111 ");
    expect(wrapper.find("[data-testid=support-operator-error]").exists()).toBe(false);
    await wrapper.get("[data-testid=support-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/support-grants")[0])).toEqual({ hours: 72, operator_id: "0b6f0c1e-1111-4111-8111-111111111111" });

    // 兩段撤銷：焦點跟著移到「確定撤銷」，「先不要」再回到「撤銷」
    (wrapper.get("[data-testid=support-revoke-3]").element as HTMLButtonElement).click();
    await settle();
    expect(document.activeElement).toBe(wrapper.get("[data-testid=support-revoke-confirm-3]").element);
    (wrapper.get("[data-testid=support-revoke-cancel-3]").element as HTMLButtonElement).click();
    await settle();
    expect(document.activeElement).toBe(wrapper.get("[data-testid=support-revoke-3]").element);
    (wrapper.get("[data-testid=support-revoke-3]").element as HTMLButtonElement).click();
    await settle();
    (wrapper.get("[data-testid=support-revoke-confirm-3]").element as HTMLButtonElement).click();
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/support-grants/3/revoke")[0])).toEqual({});
  });
});

describe("support mode", () => {
  it("captures the entry token before anything and removes it from the URL", () => {
    const replaceState = vi.fn();
    const loc = { pathname: "/", search: "?support_token=abcdefghijklmnopqrstuvwxyz012345&x=1", hash: "" } as Location;
    expect(captureSupportToken(loc, { replaceState } as unknown as History)).toBe(true);
    expect(replaceState).toHaveBeenCalledWith(null, "", "/?x=1#/support");
    expect(peekSupportToken()).toBe("abcdefghijklmnopqrstuvwxyz012345");
    // 沒有權杖的網址不動
    const untouched = vi.fn();
    expect(captureSupportToken({ pathname: "/", search: "", hash: "#/overview" } as Location, { replaceState: untouched } as unknown as History)).toBe(false);
    expect(untouched).not.toHaveBeenCalled();
  });

  it("asks before redeeming, then starts the session", async () => {
    holdSupportToken("abcdefghijklmnopqrstuvwxyz012345");
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      "POST /api/v1/support/session/start": { grant_id: 3, company_id: C1, company_name: "好客商行", expires_at: "2026-11-21T01:00:00Z" },
      "/api/v1/support/session": SUPPORT_INFO,
      "/api/v1/workspace/view": supportView(),
    });
    const { wrapper, router } = await mountApp("/support");
    expect(wrapper.find("[data-testid=page-support-entry]").exists()).toBe(true);
    // 沒有按確認前不兌換
    expect(callsTo(fetchMock, "/api/v1/support/session/start")).toHaveLength(0);
    await wrapper.get("[data-testid=support-enter]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/support/session/start")[0])).toEqual({ token: "abcdefghijklmnopqrstuvwxyz012345" });
    expect(readSupport()).toEqual({ grant_id: "3", company_id: C1 });
    expect(peekSupportToken()).toBeNull();
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(wrapper.get("[data-testid=support-band-text]").text()).toMatch(/^平台支援人員檢視中（唯讀，2026\/11\/21 09:00失效）$/);
  });

  it("does not redeem in a browser that is already signed in", async () => {
    holdSupportToken("abcdefghijklmnopqrstuvwxyz012345");
    const fetchMock = stubApi({ "/api/health": PROD_HEALTH, "/api/v1/auth/me": session(), "/api/v1/workspace/view": ownerView() });
    const { wrapper } = await mountApp("/support");
    expect(wrapper.get("[data-testid=support-signed-in]").text()).toContain("boss@example.com");
    expect((wrapper.get("[data-testid=support-enter]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=support-enter]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/support/session/start")).toHaveLength(0);
  });

  it("does not redeem while the sign-in state is unknown", async () => {
    holdSupportToken("abcdefghijklmnopqrstuvwxyz012345");
    let failing = true;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => (failing ? json(503, { error: { code: "unavailable", message: "忙碌" } }) : json(200, session())),
      "/api/v1/workspace/view": ownerView(),
    });
    const { wrapper } = await mountApp("/support");
    expect(wrapper.get("[data-testid=support-check-failed]").text()).toBe("無法確認這個瀏覽器的登入狀態，請重新讀取後再進入");
    expect((wrapper.get("[data-testid=support-enter]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=support-enter]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/support/session/start")).toHaveLength(0);
    // 重新讀取：其實已經登入，仍然不兌換
    failing = false;
    await wrapper.get("[data-testid=support-recheck]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=support-check-failed]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=support-signed-in]").exists()).toBe(true);
    expect((wrapper.get("[data-testid=support-enter]").element as HTMLButtonElement).disabled).toBe(true);
  });

  it("support mode uses session endpoint and header", async () => {
    saveSupport({ grant_id: "3", company_id: C1 });
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/support/session": SUPPORT_INFO,
      "/api/v1/workspace/view": supportView(),
      "/api/v1/limits": { write_allowed: true, read_only_reason: null, message: null, days_left: null, plan_name: null, warnings: [], seats: { used: 2, limit: 5 } },
    });
    const { wrapper, router } = await mountApp("/overview");
    // 以 /support/session 取代 /auth/me
    expect(callsTo(fetchMock, "/api/v1/auth/me", "GET")).toHaveLength(0);
    const [me] = callsTo(fetchMock, "/api/v1/support/session", "GET");
    expect(header(me, "X-Support-Grant")).toBe("3");
    expect(header(me, "X-Company-Id")).toBe(C1);
    // 之後每個請求都帶 X-Support-Grant 與 X-Company-Id
    const [view] = callsTo(fetchMock, "/api/v1/workspace/view", "GET");
    expect(header(view, "X-Support-Grant")).toBe("3");
    expect(header(view, "X-Company-Id")).toBe(C1);
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(wrapper.find("[data-testid=support-band]").exists()).toBe(true);
    // 支援模式不讀 /api/v1/limits（每次讀取都會在公司的操作紀錄留下一筆查看）
    expect(callsTo(fetchMock, "/api/v1/limits", "GET")).toHaveLength(0);
    expect(wrapper.find("[data-testid=read-only-band]").exists()).toBe(false);
    // 支援模式不顯示帳號與公司切換，寫入按鈕一律停用（即使唯讀期間允許的表單）
    expect(wrapper.find("[data-testid=account-link]").exists()).toBe(false);
    const dialog = mount(FormDialog, { props: { open: true, title: "x", fields: [{ name: "a", label: "A" }], allowedWhenReadOnly: true }, attachTo: document.body });
    await settle();
    const submit = document.body.querySelector<HTMLButtonElement>(".dlg button[type=submit]")!;
    expect(submit.disabled).toBe(true);
    expect(submit.getAttribute("title")).toBe(SUPPORT_WRITE_BLOCKED);
    dialog.unmount();
    // 帳號頁不開放
    await router.push("/account");
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");
  });

  it("revoked grant ends support mode", async () => {
    saveSupport({ grant_id: "3", company_id: C1 });
    let revoked = false;
    const gone = () => json(404, { error: { code: "support_grant_missing", message: "找不到有效的支援授權" } });
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/support/session": () => (revoked ? gone() : json(200, SUPPORT_INFO)),
      "/api/v1/workspace/view": () => (revoked ? gone() : json(200, supportView())),
      "/api/v1/company": () => (revoked ? gone() : json(200, {})),
    });
    const { wrapper, router } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=support-band]").exists()).toBe(true);
    revoked = true;
    const { get } = await import("../src/api/client");
    await get("/api/v1/company").catch(() => undefined);
    await settle();
    expect(router.currentRoute.value.path).toBe("/support");
    expect(wrapper.find("[data-testid=support-ended]").exists()).toBe(true);
    expect(readSupport()).toBeNull();
    expect(wrapper.find("[data-testid=support-band]").exists()).toBe(false);
  });
});
