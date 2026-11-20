import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getCompanyId } from "../src/api/client";
import { holdLinkToken } from "../src/lib/linkToken";
import { useAuthStore } from "../src/stores/auth";
import { useWorkspaceStore } from "../src/stores/workspace";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C2, F1, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const FIRM = { id: F1, name: "大明記帳事務所", tax_id: null, role: "firm_owner" };
const CLIENT = "44444444-4444-4444-8444-444444444444";
const PENDING_CLIENT = "55555555-5555-4555-8555-555555555555";

function firmSession(over: Record<string, unknown> = {}) {
  return session({ companies: [], firms: [FIRM], active_company_id: null, ...over });
}

const FIRM_READ = {
  firm: { id: F1, name: "大明記帳事務所", tax_id: null, created_at: "2026-11-01T00:00:00Z" },
  role: "firm_owner",
  members: [
    { account_id: "a1", email: "boss@example.com", display_name: "王小明", role: "firm_owner", role_label: "事務所負責人（後端）", joined_at: "2026-11-01T00:00:00Z" },
    { account_id: "s1", email: "staff@example.com", display_name: "林小華", role: "firm_staff", role_label: "事務所同仁（後端）", joined_at: "2026-11-02T00:00:00Z" },
  ],
  invitations: [],
};

const CLIENTS = {
  clients: [
    {
      engagement_id: "e1",
      company_id: CLIENT,
      name: "好鄰居小吃",
      tax_id: "04595257",
      engagement_status: "active",
      initiated_by: "firm",
      created_at: "2026-11-01T00:00:00Z",
      activated_at: "2026-11-02T00:00:00Z",
      assignees: [],
    },
    {
      engagement_id: "e2",
      company_id: PENDING_CLIENT,
      name: "等待中商號",
      tax_id: "12345675",
      engagement_status: "pending",
      initiated_by: "company",
      created_at: "2026-11-03T00:00:00Z",
      activated_at: null,
      assignees: [],
    },
  ],
  outgoing: [
    { invite_id: "i1", invitee_email: "owner@shop.tw", sent_at: "2026-11-03T01:00:00Z", status: "pending" },
    { invite_id: "i2", invitee_email: "old@shop.tw", sent_at: "2026-11-01T01:00:00Z", status: "accepted" },
  ],
};

describe("firm home", () => {
  it("a firm-only account lands on the clients list and enters a client", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients?page=1`]: CLIENTS,
      "POST /api/v1/company/switch": { active_company_id: CLIENT, csrf: "csrf-client", roles: ["bookkeeper"] },
      "/api/v1/workspace/view": (_u: string, init: RequestInit) => json(200, roleView("bookkeeper", new Headers(init.headers).get("X-Company-Id") ?? "", "csrf-client")),
      "/api/v1/crm/records?collection=customers&limit=50": { items: [], next_cursor: null },
    });
    const { wrapper, router } = await mountApp("/overview");
    expect(router.currentRoute.value.path).toBe(`/firm/${F1}`);
    const list = wrapper.get("[data-testid=clients-list]");
    expect(list.text()).toContain("好鄰居小吃");
    // 尚未接受的委任不在客戶清單中當成可進入的客戶
    expect(wrapper.find(`[data-testid=client-open-${PENDING_CLIENT}]`).exists()).toBe(false);

    await wrapper.get(`[data-testid=client-open-${CLIENT}]`).trigger("click");
    await settle();
    await settle();
    const [sw] = callsTo(fetchMock, "/api/v1/company/switch");
    expect(bodyOf(sw)).toEqual({ company_id: CLIENT });
    expect(getCompanyId()).toBe(CLIENT);
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/m/crm"), { timeout: 5000 });
    await vi.waitFor(() => expect(useWorkspaceStore().companyView?.company.id).toBe(CLIENT));
    const views = callsTo(fetchMock, "/api/v1/workspace/view", "GET");
    expect(header(views[views.length - 1], "X-Company-Id")).toBe(CLIENT);
    // 頂列顯示目前的客戶公司
    expect(wrapper.get("[data-testid=company-switcher]").text()).toContain("客戶公司");
    // 記帳士在客戶公司：導覽有客戶清單與操作紀錄，沒有委任管理
    const nav = wrapper.get("nav.rail").text();
    expect(nav).toContain("客戶清單");
    expect(nav).toContain("操作紀錄");
    expect(nav).not.toContain("委任記帳");
  });

  it("reloading inside a client keeps the client company", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession({ active_company_id: CLIENT }),
      "/api/v1/workspace/view": roleView("bookkeeper", CLIENT),
      "/api/v1/crm/records?collection=customers&limit=50": { items: [], next_cursor: null },
    });
    const { router } = await mountApp("/m/crm");
    expect(router.currentRoute.value.path).toBe("/m/crm");
    expect(useAuthStore().activeCompanyId).toBe(CLIENT);
  });
});

describe("losing a client", () => {
  it("company_missing inside a client company returns to the clients list", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession({ active_company_id: CLIENT }),
      "/api/v1/workspace/view": () => json(404, { error: { code: "company_missing", message: "找不到公司" } }),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients?page=1`]: { clients: [], outgoing: [] },
    });
    const { router } = await mountApp("/m/crm");
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe(`/firm/${F1}`), { timeout: 5000 });
    expect(useAuthStore().activeCompanyId).toBeNull();
    expect(getCompanyId()).toBeNull();
  });

  it("an account with its own company switches back to it when a client is lost", async () => {
    const OWN = { id: C2, name: "第二間公司", tax_id: "12345675", roles: ["owner"] };
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ companies: [OWN], firms: [FIRM], active_company_id: CLIENT }),
      "/api/v1/workspace/view": (_u: string, init: RequestInit) =>
        new Headers(init.headers).get("X-Company-Id") === C2
          ? json(200, roleView("owner", C2))
          : json(404, { error: { code: "company_missing", message: "找不到公司" } }),
      "POST /api/v1/company/switch": { active_company_id: C2, csrf: "csrf-2", roles: ["owner"] },
    });
    const { router } = await mountApp("/m/crm");
    await vi.waitFor(() => expect(useAuthStore().activeCompanyId).toBe(C2), { timeout: 5000 });
    // 後端也記住新的公司，重新整理不會再遇到同一個 company_missing
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/switch")[0])).toEqual({ company_id: C2 });
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe("/overview"), { timeout: 5000 });
  });

  it("a firm-only account that lost a client does not retry it after reloading", async () => {
    const routes = {
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession({ active_company_id: CLIENT }),
      "/api/v1/workspace/view": () => json(404, { error: { code: "company_missing", message: "找不到公司" } }),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients?page=1`]: { clients: [], outgoing: [] },
    };
    stubApi(routes);
    const first = await mountApp("/m/crm");
    await vi.waitFor(() => expect(first.router.currentRoute.value.path).toBe(`/firm/${F1}`), { timeout: 5000 });
    first.wrapper.unmount();
    // 重新整理：新的 pinia 與 client，但同一個分頁（sessionStorage 還在）
    const { setActivePinia, createPinia } = await import("pinia");
    setActivePinia(createPinia());
    const fetchMock = stubApi(routes);
    const { router } = await mountApp("/m/crm");
    expect(router.currentRoute.value.path).toBe(`/firm/${F1}`);
    expect(callsTo(fetchMock, "/api/v1/workspace/view", "GET")).toHaveLength(0);
  });

  it("home is the clients list inside a client, and the own company otherwise", async () => {
    const OWN = { id: C2, name: "第二間公司", tax_id: "12345675", roles: ["owner"] };
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ companies: [OWN], firms: [FIRM], active_company_id: C2 }),
      "/api/v1/workspace/view": roleView("owner", C2),
    });
    const { router } = await mountApp("/overview");
    expect(router.currentRoute.value.path).toBe("/overview");
    const { homePath } = await import("../src/modules/company/production");
    expect(homePath()).toBe("/overview");
    const { setCompanyId } = await import("../src/api/client");
    useAuthStore().activeCompanyId = CLIENT;
    setCompanyId(CLIENT);
    expect(useAuthStore().inClientCompany).toBe(true);
    expect(homePath()).toBe(`/firm/${F1}`);
  });

  it("self-hosted deployments have no firm pages", async () => {
    stubApi({
      "/api/health": { ...PROD_HEALTH, deployment: "self_hosted" },
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
    });
    const { wrapper, router } = await mountApp("/company/engagements");
    expect(router.currentRoute.value.path).toBe("/overview");
    await router.push(`/firm/${F1}`);
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(wrapper.get("nav.rail").text()).not.toContain("委任記帳");
  });
});

describe("two-way engagement invites", () => {
  it("company side: outgoing invites show only the email, can be revoked, and incoming ones can be accepted", async () => {
    let outgoing = [
      { invite_id: "i1", invitee_email: "firm@ledger.tw", sent_at: "2026-11-03T01:00:00Z", status: "pending" },
      { invite_id: "i0", invitee_email: "old@ledger.tw", sent_at: "2026-10-03T01:00:00Z", status: "revoked" },
    ];
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company/engagements": () =>
        json(200, {
          engagements: [
            {
              id: "e9",
              firm: { id: F1, name: "大明記帳事務所", tax_id: null },
              status: "pending",
              initiated_by: "firm",
              created_at: "2026-11-03T00:00:00Z",
              activated_at: null,
              ended_at: null,
            },
          ],
          outgoing,
        }),
      "POST /api/v1/company/engagements/invite": () => {
        outgoing = [{ invite_id: "i2", invitee_email: "new@ledger.tw", sent_at: "2026-11-03T02:00:00Z", status: "pending" }, ...outgoing];
        return json(202, { status: "sent" });
      },
      "POST /api/v1/company/engagements/invites/i1/revoke": { result: "i1", version: 5 },
      "POST /api/v1/company/engagements/e9/accept": { result: "e9", version: 6 },
    });
    const { wrapper } = await mountApp("/company/engagements");
    const out = wrapper.get("[data-testid=outgoing-list]");
    expect(out.text()).toContain("firm@ledger.tw");
    expect(out.text()).toContain("等對方回覆");
    expect(out.text()).toContain("已撤回");
    // 只有等待中的邀請可以撤回
    expect(wrapper.find("[data-testid=outgoing-revoke-i0]").exists()).toBe(false);

    await wrapper.get("[data-testid=engagement-invite-email]").setValue("new@ledger.tw");
    await wrapper.get("[data-testid=engagement-invite-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/company/engagements/invite")[0])).toEqual({ email: "new@ledger.tw" });
    expect(wrapper.text()).toContain("new@ledger.tw");
    expect(wrapper.get("[data-testid=engagement-invite-sent]").text()).toContain("對方接受之後");

    await wrapper.get("[data-testid=outgoing-revoke-i1]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company/engagements/invites/i1/revoke")).toHaveLength(1);

    // 收到的邀請：看得到發起的事務所，可以接受或拒絕
    const incoming = wrapper.get("[data-testid=engagement-e9]");
    expect(incoming.text()).toContain("大明記帳事務所");
    expect(incoming.find("[data-testid=engagement-decline-e9]").exists()).toBe(true);
    await incoming.get("[data-testid=engagement-accept-e9]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/company/engagements/e9/accept")).toHaveLength(1);
  });

  it("firm side: inbox accept, outgoing revoke and status", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients`]: CLIENTS,
      [`POST /api/v1/firm/${F1}/engagements/e2/accept`]: { id: "e2", status: "active" },
      [`POST /api/v1/firm/${F1}/engagements/invites/i1/revoke`]: { status: "revoked" },
      [`POST /api/v1/firm/${F1}/engagements/invite`]: () => json(202, { status: "sent" }),
    });
    const { wrapper } = await mountApp(`/firm/${F1}/engagements`);
    const inbox = wrapper.get("[data-testid=firm-inbox]");
    expect(inbox.text()).toContain("等待中商號");
    const out = wrapper.get("[data-testid=outgoing-list]");
    expect(out.text()).toContain("owner@shop.tw");
    expect(out.text()).toContain("等對方回覆");
    expect(out.text()).toContain("已接受");

    await wrapper.get("[data-testid=engagement-invite-email]").setValue("owner2@shop.tw");
    await wrapper.get("[data-testid=engagement-invite-form]").trigger("submit");
    await settle();
    const [invite] = callsTo(fetchMock, `/api/v1/firm/${F1}/engagements/invite`);
    expect(bodyOf(invite)).toEqual({ email: "owner2@shop.tw" });
    expect(header(invite, "x-csrf-token")).toBe("csrf-1");

    await wrapper.get("[data-testid=outgoing-revoke-i1]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `/api/v1/firm/${F1}/engagements/invites/i1/revoke`)).toHaveLength(1);

    await wrapper.get("[data-testid=engagement-accept-e2]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `/api/v1/firm/${F1}/engagements/e2/accept`)).toHaveLength(1);
  });
});

describe("assign staff", () => {
  it("firm members show the backend role labels", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
    });
    const { wrapper } = await mountApp(`/firm/${F1}/members`);
    await settle();
    expect(wrapper.text()).toContain("事務所負責人（後端）");
    expect(wrapper.text()).toContain("事務所同仁（後端）");
  });

  it("the firm owner assigns staff to a client", async () => {
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients`]: CLIENTS,
      [`POST /api/v1/firm/${F1}/engagements/e1/assign`]: { id: "e1", account_ids: ["s1"] },
    });
    const { wrapper } = await mountApp(`/firm/${F1}/engagements`);
    await wrapper.get("[data-testid=assign-e1-s1]").setValue(true);
    await wrapper.get("[data-testid=assign-save-e1]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `/api/v1/firm/${F1}/engagements/e1/assign`);
    expect(bodyOf(call)).toEqual({ account_ids: ["s1"] });
  });
});

describe("firm accounts", () => {
  it("creating a firm reloads the account and opens the firm", async () => {
    let created = false;
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(200, created ? firmSession() : session({ companies: [], active_company_id: null })),
      "POST /api/v1/firm": () => {
        created = true;
        return json(200, { firm: { id: F1, name: "大明記帳事務所", tax_id: null, created_at: "2026-11-01T00:00:00Z" }, role: "firm_owner" });
      },
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients?page=1`]: { clients: [], outgoing: [] },
    });
    const { wrapper, router } = await mountApp("/firm/new");
    await wrapper.get("[data-testid=firm-name]").setValue("大明記帳事務所");
    await wrapper.get("[data-testid=firm-create-form]").trigger("submit");
    await settle();
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe(`/firm/${F1}`), { timeout: 5000 });
    expect(useAuthStore().firms).toHaveLength(1);
  });

  it("accepts a staff invitation from the mail link", async () => {
    const TOKEN = "f".repeat(64);
    holdLinkToken("accept-firm-invite", TOKEN);
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session({ companies: [], active_company_id: null }),
      "POST /api/v1/firm/invitations/accept": { firm: { id: F1, name: "大明記帳事務所", tax_id: null, created_at: "2026-11-01T00:00:00Z" }, role: "firm_staff" },
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients?page=1`]: { clients: [] },
    });
    const { wrapper } = await mountApp("/accept-firm-invite");
    expect(wrapper.text()).toContain("加入事務所");
    await wrapper.get("[data-testid=firm-invite-accept]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/firm/invitations/accept")[0])).toEqual({ token: TOKEN });
  });

  it("company members never see the firm pages in simulation", async () => {
    stubApi({ "/api/health": { name: "erpcrm", version: "0.1.0" } });
    const { router } = await mountApp(`/firm/${F1}`);
    expect(router.currentRoute.value.path).not.toBe(`/firm/${F1}`);
    void C2;
  });
});

describe("invite mail deferred (SP6 T23)", () => {
  it("firm engagement invite explains a deferred mail", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`/api/v1/firm/${F1}/clients`]: CLIENTS,
      [`POST /api/v1/firm/${F1}/engagements/invite`]: () => json(202, { status: "sent", mail_deferred: true }),
    });
    const { wrapper } = await mountApp(`/firm/${F1}/engagements`);
    await wrapper.get("[data-testid=engagement-invite-email]").setValue("owner2@shop.tw");
    await wrapper.get("[data-testid=engagement-invite-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=engagement-invite-sent]").text()).toContain("委任邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出");
  });

  it("firm staff invite explains a deferred mail", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": firmSession(),
      [`/api/v1/firm/${F1}`]: FIRM_READ,
      [`POST /api/v1/firm/${F1}/members/invite`]: () => json(202, { status: "sent", mail_deferred: true }),
    });
    const { wrapper } = await mountApp(`/firm/${F1}/members`);
    await wrapper.get("[data-testid=firm-invite-email]").setValue("staff@ledger.tw");
    await wrapper.get("[data-testid=firm-invite-form]").trigger("submit");
    await settle();
    expect(wrapper.text()).toContain("邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出；對方登入後也可以在『我的邀請』直接接受。");
  });
});
