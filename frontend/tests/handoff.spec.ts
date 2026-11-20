import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSession } from "../src/api/client";
import { useAuthStore } from "../src/stores/auth";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, C2, F1, roleView, TEMPLATES } from "./prodHarness";
import "../src/modules/auth/InvitationsInboxPage.vue";

/** SP6 Task 23：SP1 交接（統一編號申請、邀請信延後、我的邀請）與建立公司的個資委託處理條款。 */

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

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

const NO_COMPANY = session({ companies: [], active_company_id: null });

describe("create company", () => {
  it("tax id taken offers claim", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NO_COMPANY,
      "/api/templates": TEMPLATES,
      "/api/v1/legal": { documents: [] },
      "POST /api/v1/company": () => json(409, { error: { code: "tax_id_taken", message: "這個統一編號已經建立過公司" } }),
      "POST /api/v1/company/tax-id-claims": (_u: string, init: RequestInit) =>
        bodyOf([null, init]).note
          ? json(202, { id: 7, status: "open", message: "已收到申請。我們會以 email 聯絡你核對公司登記資料（後端）" })
          : json(409, { error: { code: "tax_id_claim_exists", message: "你已經申請過這個統一編號（後端）" } }),
    });
    const { wrapper } = await mountApp("/company/new");
    await wrapper.get("[data-testid=company-name]").setValue("好客商行");
    await wrapper.get("[data-testid=company-tax-id]").setValue("04595257");
    expect(wrapper.find("[data-testid=tax-id-taken]").exists()).toBe(false);
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    expect(wrapper.find("[data-testid=tax-id-taken]").exists()).toBe(true);
    // 錯誤照登後端（不再另外說「請公司負責人寄邀請」，與下方的申請說明不衝突）
    expect(wrapper.get("[data-testid=company-create-error]").text()).toBe("這個統一編號已經建立過公司");

    await wrapper.get("[data-testid=tax-id-claim-open]").trigger("click");
    await settle();
    // 統一編號帶入剛才填的值
    expect(inBody<HTMLInputElement>("[data-testid=tax-id-claim-tax]").value).toBe("04595257");
    // 錯誤照登後端
    inBody<HTMLButtonElement>("[data-testid=tax-id-claim-submit]").click();
    await settle();
    expect(inBody("[data-testid=tax-id-claim-error]").textContent).toBe("你已經申請過這個統一編號（後端）");

    await typeInto("[data-testid=tax-id-claim-note]", "登記負責人：王小明");
    inBody<HTMLButtonElement>("[data-testid=tax-id-claim-submit]").click();
    await settle();
    const calls = callsTo(fetchMock, "/api/v1/company/tax-id-claims");
    expect(bodyOf(calls[1])).toEqual({ tax_id: "04595257", note: "登記負責人：王小明" });
    expect(inBody("[data-testid=tax-id-claim-received]").textContent).toBe("已收到申請。我們會以 email 聯絡你核對公司登記資料（後端）");
  });

  it("self-hosted offers no claim", async () => {
    stubApi({
      "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" },
      "/api/v1/auth/me": NO_COMPANY,
      "/api/templates": TEMPLATES,
      "POST /api/v1/company": () => json(409, { error: { code: "tax_id_taken", message: "這個統一編號已經建立過公司" } }),
    });
    const { wrapper } = await mountApp("/company/new");
    await wrapper.get("[data-testid=company-name]").setValue("好客商行");
    await wrapper.get("[data-testid=company-tax-id]").setValue("04595257");
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    expect(wrapper.find("[data-testid=company-create-error]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=tax-id-taken]").exists()).toBe(false);
  });

  it("company dpa checkbox sends the current version", async () => {
    let created = false;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, created ? session({ csrf: "csrf-new" }) : NO_COMPANY),
      "/api/templates": TEMPLATES,
      "/api/v1/legal": {
        documents: [
          { kind: "terms", label: "服務條款（後端）", version: 3, effective_at: "2026-11-01T00:00:00Z", scope: "account", request_field: "accept" },
          { kind: "dpa", label: "個資委託處理條款（後端）", version: 2, effective_at: "2026-11-01T00:00:00Z", scope: "company", request_field: "accept_dpa" },
        ],
      },
      "POST /api/v1/company": () => {
        created = true;
        return json(200, { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail" }, roles: ["owner"], csrf: "csrf-new" });
      },
      "/api/v1/workspace/view": roleView("owner", C1, "csrf-new"),
    });
    const { wrapper, router } = await mountApp("/company/new");
    expect(wrapper.findAll("[data-testid=company-legal] input[type=checkbox]")).toHaveLength(1);
    expect(wrapper.get("[data-testid=company-legal-link-dpa]").attributes("href")).toContain("/legal/dpa");
    await wrapper.get("[data-testid=company-name]").setValue("好客商行");
    await wrapper.get("[data-testid=company-tax-id]").setValue("04595257");
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company")).toHaveLength(0);
    expect(wrapper.get("[data-testid=company-create-error]").text()).toContain("個資委託處理條款（後端）");
    await wrapper.get("[data-testid=company-accept-dpa]").setValue(true);
    await wrapper.get("[data-testid=company-create-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company")[0])).toEqual({ name: "好客商行", tax_id: "04595257", industry: "retail", accept_dpa: 2 });
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
  });
});

describe("members invite", () => {
  const MEMBERS = {
    members: [{ account_id: "a1", email: "boss@example.com", display_name: "王小明", roles: ["owner"], role_labels: ["老闆"], joined_at: "2026-11-01T00:00:00Z" }],
    role_options: [{ value: "sales", label: "業務（後端）", hint: "管客戶" }],
  };

  it("invite deferred notice", async () => {
    let deferred = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company/members": MEMBERS,
      "/api/v1/company/invitations": { invitations: [] },
      "POST /api/v1/company/members/invite": () => json(200, deferred ? { result: "inv-2", version: 4, mail_deferred: true } : { result: "inv-1", version: 3 }),
    });
    const { wrapper } = await mountApp("/company/members");
    await wrapper.get("[data-testid=invite-email]").setValue("new@example.com");
    await wrapper.get("[data-testid=invite-role-sales]").setValue(true);
    await wrapper.get("[data-testid=invite-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=members-notice]").text()).toContain("邀請信已寄到 new@example.com");

    deferred = true;
    await wrapper.get("[data-testid=invite-email]").setValue("busy@example.com");
    await wrapper.get("[data-testid=invite-role-sales]").setValue(true);
    await wrapper.get("[data-testid=invite-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=members-notice]").text()).toBe(
      "邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出；對方登入後也可以在『我的邀請』直接接受。",
    );
  });
});

describe("my invitations", () => {
  const INBOX = {
    invitations: [
      {
        kind: "company",
        id: "inv-1",
        inviter_name: "林老闆",
        company_or_firm_name: "第二間公司",
        roles: ["sales"],
        role_labels: ["業務（後端）"],
        expires_at: "2026-11-28T00:00:00Z",
      },
      {
        kind: "firm",
        id: "fin-1",
        inviter_name: null,
        company_or_firm_name: "誠信記帳事務所",
        roles: ["firm_staff"],
        role_labels: ["事務所同仁（後端）"],
        expires_at: "2026-11-28T00:00:00Z",
      },
    ],
  };

  it("inbox accept", async () => {
    let accepted = false;
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () =>
        json(
          200,
          accepted
            ? session({ companies: [{ id: C2, name: "第二間公司", tax_id: "12345675", roles: ["sales"] }], active_company_id: C2, csrf: "csrf-joined" })
            : NO_COMPANY,
        ),
      "/api/v1/auth/invitations": () => json(200, accepted ? { invitations: [INBOX.invitations[1]] } : INBOX),
      "POST /api/v1/auth/invitations/company/inv-1/accept": () => {
        accepted = true;
        return json(200, { company: { id: C2, name: "第二間公司", tax_id: "12345675", industry: "retail" }, roles: ["sales"], csrf: "csrf-joined" });
      },
      "/api/v1/workspace/view": roleView("sales", C2, "csrf-joined"),
    });
    const { wrapper, router } = await mountApp("/account/invitations");
    expect(router.currentRoute.value.name).toBe("account-invitations");
    const row = wrapper.get("[data-testid=invitation-inv-1]");
    expect(row.text()).toContain("第二間公司");
    expect(row.text()).toContain("林老闆");
    expect(row.text()).toContain("業務（後端）");
    expect(wrapper.get("[data-testid=invitation-fin-1]").text()).toContain("事務所同仁（後端）");

    await wrapper.get("[data-testid=invitation-accept-inv-1]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/auth/invitations/company/inv-1/accept");
    expect(bodyOf(call)).toEqual({});
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
    expect(useAuthStore().activeCompanyId).toBe(C2);
    expect(getSession().csrf).toBe("csrf-joined");
  });

  it("inbox accept failure shows the backend message", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": NO_COMPANY,
      "/api/v1/auth/invitations": INBOX,
      "POST /api/v1/auth/invitations/firm/fin-1/accept": () => json(404, { error: { code: "invitation_missing", message: "找不到這份邀請（後端）" } }),
    });
    const { wrapper, router } = await mountApp("/account/invitations");
    await wrapper.get("[data-testid=invitation-accept-fin-1]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=invitations-error]").text()).toBe("找不到這份邀請（後端）");
    expect(router.currentRoute.value.name).toBe("account-invitations");
  });

  it("firm invitation goes to the clients list", async () => {
    let accepted = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, accepted ? session({ companies: [], active_company_id: null, firms: [{ id: F1, name: "誠信記帳事務所", role: "firm_staff" }] }) : NO_COMPANY),
      "/api/v1/auth/invitations": { invitations: [INBOX.invitations[1]] },
      "POST /api/v1/auth/invitations/firm/fin-1/accept": () => {
        accepted = true;
        return json(200, { firm: { id: F1 } });
      },
    });
    const { wrapper, router } = await mountApp("/account/invitations");
    await wrapper.get("[data-testid=invitation-accept-fin-1]").trigger("click");
    await settle();
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe(`/firm/${F1}`), { timeout: 5000 });
    expect(useAuthStore().firms.map((f) => f.id)).toEqual([F1]);
  });
});
