import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getCompanyId, getSession } from "../src/api/client";
import { useAuthStore } from "../src/stores/auth";
import { useWorkspaceStore } from "../src/stores/workspace";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, C2, roleView, TEMPLATES } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const MEMBERS = {
  members: [
    { account_id: "a1", email: "boss@example.com", display_name: "王小明", roles: ["owner"], role_labels: ["老闆"], joined_at: "2026-11-01T00:00:00Z" },
    { account_id: "a2", email: "sales@example.com", display_name: "陳美玲", roles: ["sales"], role_labels: ["業務（後端）"], joined_at: "2026-11-02T00:00:00Z" },
  ],
  // 可以指派的角色、名稱與說明都由後端給（Ruling T13-roles）
  role_options: [
    { value: "owner", label: "老闆", hint: "什麼都能做" },
    { value: "accountant", label: "會計（後端）", hint: "看帳" },
    { value: "sales", label: "業務（後端）", hint: "管客戶" },
    { value: "warehouse", label: "倉管（後端）", hint: "看客戶" },
  ],
};

describe("create company", () => {
  it("explains an invalid tax id", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ companies: [], active_company_id: null }),
      "/api/templates": TEMPLATES,
      "POST /api/v1/company": () => json(422, { error: { code: "tax_id_invalid", message: "統一編號不正確，請確認 8 碼數字" } }),
    });
    const { wrapper, router } = await mountApp("/company/new");
    expect(router.currentRoute.value.name).toBe("company-create");
    await wrapper.get("[data-testid=company-name]").setValue("好客商行");
    await wrapper.get("[data-testid=company-tax-id]").setValue("12345678");
    await wrapper.get("[data-testid=company-industry]").setValue("retail");
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/company");
    expect(bodyOf(call)).toEqual({ name: "好客商行", tax_id: "12345678", industry: "retail" });
    const error = wrapper.get("[data-testid=company-create-error]");
    expect(error.text()).toContain("統一編號");
    expect(error.text()).toContain("8 位數字");
    expect(router.currentRoute.value.name).toBe("company-create");
  });

  it("enters the new company after it is created", async () => {
    let created = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        json(
          200,
          created
            ? session({ companies: [{ id: C1, name: "好客商行", tax_id: "04595257", roles: ["owner"] }], active_company_id: C1, csrf: "csrf-new" })
            : session({ companies: [], active_company_id: null }),
        ),
      "/api/templates": TEMPLATES,
      "POST /api/v1/company": () => {
        created = true;
        return json(200, { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail" }, roles: ["owner"], csrf: "csrf-new" });
      },
      "/api/v1/workspace/view": roleView("owner", C1, "csrf-new"),
    });
    const { wrapper, router } = await mountApp("/company/new");
    await wrapper.get("[data-testid=company-name]").setValue("好客商行");
    await wrapper.get("[data-testid=company-tax-id]").setValue("04595257");
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
    expect(useAuthStore().activeCompanyId).toBe(C1);
    expect(getSession().csrf).toBe("csrf-new");
  });
});

describe("company switcher", () => {
  it("after switching every request carries the new company", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": (_u: string, init: RequestInit) =>
        json(200, new Headers(init.headers).get("X-Company-Id") === C2 ? roleView("sales", C2, "csrf-v2") : roleView("owner", C1)),
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["sales"] },
      "/api/v1/company": (_u: string, init: RequestInit) =>
        json(200, { company: { id: new Headers(init.headers).get("X-Company-Id"), name: "第二間公司", tax_id: "12345675", industry: "retail", modules: ["crm"], created_at: "2026-11-01T00:00:00Z" } }),
    });
    const { wrapper, router } = await mountApp("/overview");
    expect(wrapper.get("[data-testid=company-switcher]").text()).toContain("好客商行");
    await wrapper.get("[data-testid=company-switcher]").trigger("click");
    await wrapper.get(`[data-testid=switch-company-${C2}]`).trigger("click");
    await settle();
    await settle();
    const [sw] = callsTo(fetchMock, "/api/v1/company/switch");
    expect(bodyOf(sw)).toEqual({ company_id: C2 });
    expect(header(sw, "x-csrf-token")).toBe("csrf-view");
    expect(getCompanyId()).toBe(C2);
    const store = useWorkspaceStore();
    await vi.waitFor(() => expect(store.companyView?.company.id).toBe(C2));
    // 切換之後的 view 讀取帶新公司；之後所有請求也都帶新公司
    const switchIndex = fetchMock.mock.calls.findIndex((c) => c[0] === "/api/v1/company/switch");
    const after = fetchMock.mock.calls.slice(switchIndex + 1).filter((c) => String(c[0]).startsWith("/api/v1/") && !String(c[0]).startsWith("/api/v1/auth"));
    expect(after.length).toBeGreaterThan(0);
    for (const call of after) expect(header(call, "X-Company-Id")).toBe(C2);
    expect(wrapper.get("[data-testid=company-switcher]").text()).toContain("第二間公司");
    // 換頁之後仍帶新公司
    await router.push("/company");
    await settle();
    const profile = callsTo(fetchMock, "/api/v1/company", "GET");
    expect(profile.length).toBeGreaterThan(0);
    expect(header(profile[profile.length - 1], "X-Company-Id")).toBe(C2);
  });
});

describe("members page", () => {
  function stubMembers(over: Record<string, unknown> = {}) {
    return stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company/members": MEMBERS,
      "/api/v1/company/invitations": { invitations: [] },
      "POST /api/v1/company/members/invite": { result: "inv-1", version: 3 },
      "PATCH /api/v1/company/members/a2": { result: "a2", version: 4 },
      ...over,
    });
  }

  it("invites a member and changes a role", async () => {
    const fetchMock = stubMembers();
    const { wrapper } = await mountApp("/company/members");
    expect(wrapper.text()).toContain("陳美玲");
    // 成員的角色名稱與勾選項目照後端的 role_labels／role_options
    expect(wrapper.get("[data-testid=member-a2]").text()).toContain("業務（後端）");
    const accountantBox = wrapper.get("[data-testid=invite-role-accountant]").element.closest("label") as HTMLLabelElement;
    expect(accountantBox.textContent?.trim()).toBe("會計（後端）");
    expect(accountantBox.title).toBe("看帳");
    expect(wrapper.find("[data-testid=invite-role-bookkeeper]").exists()).toBe(false);

    await wrapper.get("[data-testid=invite-email]").setValue("new@example.com");
    await wrapper.get("[data-testid=invite-role-accountant]").setValue(true);
    await wrapper.get("[data-testid=invite-form]").trigger("submit");
    await settle();
    const [invite] = callsTo(fetchMock, "/api/v1/company/members/invite");
    expect(bodyOf(invite)).toEqual({ email: "new@example.com", roles: ["accountant"] });
    expect(header(invite, "X-Company-Id")).toBe(C1);
    expect(header(invite, "Idempotency-Key")).toBeTruthy();

    await wrapper.get("[data-testid=member-edit-a2]").trigger("click");
    await wrapper.get("[data-testid=member-role-a2-sales]").setValue(false);
    await wrapper.get("[data-testid=member-role-a2-warehouse]").setValue(true);
    await wrapper.get("[data-testid=member-save-a2]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/company/members/a2", "PATCH");
    expect(bodyOf(patch)).toEqual({ roles: ["warehouse"] });
  });

  it("explains last_owner when the last owner is removed", async () => {
    const fetchMock = stubMembers({
      "DELETE /api/v1/company/members/a1": () => json(409, { error: { code: "last_owner", message: "公司至少要有一位老闆" } }),
    });
    const { wrapper } = await mountApp("/company/members");
    await wrapper.get("[data-testid=member-remove-a1]").trigger("click");
    await wrapper.get("[data-testid=member-remove-confirm-a1]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company/members/a1", "DELETE")).toHaveLength(1);
    expect(wrapper.get("[data-testid=members-error]").text()).toContain("至少要留一位老闆");
  });

  it("members without manage permission only see the list", async () => {
    stubMembers({ "/api/v1/workspace/view": roleView("sales") });
    const { wrapper } = await mountApp("/company/members");
    expect(wrapper.text()).toContain("陳美玲");
    expect(wrapper.find("[data-testid=invite-form]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=member-edit-a2]").exists()).toBe(false);
  });
});

describe("enable modules", () => {
  const COMPANY = { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail", modules: ["inventory", "sales", "crm"], created_at: "2026-11-01T00:00:00Z" } };
  const accounting = (enabled: boolean) => ({
    key: "accounting",
    label: "會計（後端）",
    description: "傳票與報表（後端說明）",
    enabled,
    status_label: enabled ? "已啟用（後端）" : "還沒啟用（後端）",
    can_enable: !enabled,
    reason: null,
    notice: enabled ? null : "會計從開帳日 2026/10/01 開始記帳（後端說明）",
    confirm: enabled ? null : "啟用後不能關閉（後端）",
    next: enabled ? { label: "填寫期初餘額（後端）", to: "/erp/accounting/opening", explanation: "填好才完整（後端）" } : null,
  });
  const INBOX = {
    key: "settlement_inbox",
    label: "撥款報表（後端）",
    description: "撥款（後端說明）",
    enabled: false,
    status_label: "還沒啟用（後端）",
    can_enable: false,
    reason: "要先啟用會計模組（後端）",
    notice: null,
    confirm: null,
    next: null,
  };

  it("shows backend text and enables after confirming the notice", async () => {
    let enabled = false;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company": COMPANY,
      "/api/templates": TEMPLATES,
      "/api/v1/erp/settings": { opening_date: "2026-10-01", row_version: 1, opening_date_locked: true },
      "/api/v1/company/modules": () => json(200, { items: [accounting(enabled), INBOX] }),
      "POST /api/v1/company/modules/enable": () => {
        enabled = true;
        return json(200, { result: "accounting", version: 2 });
      },
    });
    const { wrapper } = await mountApp("/company");
    await settle();
    const row = wrapper.get("[data-testid=module-accounting]");
    expect(row.text()).toContain("會計（後端）");
    expect(row.text()).toContain("傳票與報表（後端說明）");
    expect(row.text()).toContain("還沒啟用（後端）");
    // 不能啟用的模組只顯示後端的原因，沒有按鈕
    expect(wrapper.get("[data-testid=module-reason-settlement_inbox]").text()).toBe("要先啟用會計模組（後端）");
    expect(wrapper.find("[data-testid=module-enable-settlement_inbox]").exists()).toBe(false);
    // 先看到啟用前的說明，再確定
    expect(wrapper.find("[data-testid=module-notice-accounting]").exists()).toBe(false);
    await wrapper.get("[data-testid=module-enable-accounting]").trigger("click");
    expect(wrapper.get("[data-testid=module-notice-accounting]").text()).toBe("會計從開帳日 2026/10/01 開始記帳（後端說明）");
    // 確定啟用旁邊重申不能關閉（後端文字）
    expect(wrapper.get("[data-testid=module-confirm-text-accounting]").text()).toBe("啟用後不能關閉（後端）");
    await wrapper.get("[data-testid=module-confirm-accounting]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/company/modules/enable");
    expect(bodyOf(call)).toEqual({ module: "accounting" });
    // 啟用後連到下一步（期初餘額）
    const next = wrapper.get("[data-testid=module-next-accounting]");
    expect(next.text()).toBe("填寫期初餘額（後端）");
    expect(next.attributes("href")).toBe("/erp/accounting/opening");
    // 按鈕消失後焦點移到下一步的連結
    expect(document.activeElement).toBe(next.element);
    expect(wrapper.get("[data-testid=module-accounting]").text()).toContain("已啟用（後端）");
    expect(wrapper.find("[data-testid=module-enable-accounting]").exists()).toBe(false);
  });

  function moduleStub(limits: unknown = { write_allowed: true, read_only_reason: null, message: null, days_left: null, plan_name: null, warnings: [], seats: { used: 1, limit: null } }) {
    return stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/limits": limits,
      "/api/v1/company": COMPANY,
      "/api/templates": TEMPLATES,
      "/api/v1/erp/settings": { opening_date: "2026-10-01", row_version: 1, opening_date_locked: true },
      "/api/v1/company/modules": { items: [accounting(false)] },
    });
  }

  it("keeps focus through the two-step confirm and describes the confirm button", async () => {
    moduleStub();
    const { wrapper } = await mountApp("/company");
    await settle();
    await wrapper.get("[data-testid=module-enable-accounting]").trigger("click");
    await settle();
    // 「啟用」換成「確定啟用」：焦點移到「確定啟用」，說明與「不能關閉」以 aria-describedby 關聯
    const confirm = wrapper.get("[data-testid=module-confirm-accounting]");
    expect(document.activeElement).toBe(confirm.element);
    const ids = (confirm.attributes("aria-describedby") ?? "").split(" ");
    expect(ids).toEqual(["module-notice-accounting", "module-confirm-text-accounting"]);
    expect(document.getElementById(ids[1])?.textContent).toBe("啟用後不能關閉（後端）");
    // 取消：焦點回到「啟用」
    await wrapper.get("[data-testid=module-cancel-accounting]").trigger("click");
    await settle();
    expect(document.activeElement).toBe(wrapper.get("[data-testid=module-enable-accounting]").element);
  });

  it("read-only disables enabling with the reason", async () => {
    const message = "試用已結束，目前只能查詢與匯出（後端）";
    const fetchMock = moduleStub({ write_allowed: false, read_only_reason: "trial_ended", message, days_left: null, plan_name: null, warnings: [], seats: { used: 1, limit: null } });
    const { wrapper } = await mountApp("/company");
    await settle();
    const button = wrapper.get("[data-testid=module-enable-accounting]");
    expect(button.attributes("disabled")).toBeDefined();
    expect(button.attributes("title")).toBe(message);
    await button.trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=module-confirm-accounting]").exists()).toBe(false);
    expect(callsTo(fetchMock, "/api/v1/company/modules/enable")).toHaveLength(0);
  });

  it("shows the backend error when enabling is refused", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company": COMPANY,
      "/api/templates": TEMPLATES,
      "/api/v1/erp/settings": { opening_date: "2026-10-01", row_version: 1, opening_date_locked: true },
      "/api/v1/company/modules": { items: [accounting(false)] },
      "POST /api/v1/company/modules/enable": () => json(403, { error: { code: "plan_module", message: "會計模組包含在進階方案（後端）" } }),
    });
    const { wrapper } = await mountApp("/company");
    await settle();
    await wrapper.get("[data-testid=module-enable-accounting]").trigger("click");
    await wrapper.get("[data-testid=module-confirm-accounting]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=module-error]").text()).toContain("會計模組包含在進階方案（後端）");
  });
});
