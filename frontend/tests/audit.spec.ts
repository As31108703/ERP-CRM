import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { auditSentence, changeLines } from "../src/modules/company/auditText";
import { callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { customer, F1, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

function entry(over: Record<string, unknown> = {}) {
  return {
    at: "2026-11-03T01:00:00Z",
    actor: { id: "a9", display_name: "王小明" },
    firm: null,
    event: "customer.update",
    event_kind: "update",
    event_label: null,
    target_kind: "customer",
    target_label: null,
    target_id: "c1",
    changes: null,
    ip: "203.0.113.5",
    user_agent: "Mozilla/5.0",
    ...over,
  };
}

const ITEMS = [
  entry({ firm: { id: F1, name: null }, changes: { phone: { changed: true } } }),
  entry({ actor: { id: "a2", display_name: "陳美玲" }, event: "customer.create", event_kind: "create", target_id: "c2", changes: { name: { from: null, to: "新客戶" } } }),
  entry({ event: "contact.update", target_kind: "contact", target_id: "k1", changes: { name: { changed: true }, notes: { from: "舊", to: "新" } } }),
  entry({ event: "customer.archive", event_kind: "transition", changes: { archived_at: { from: null, to: "2026-11-03T01:00:00Z" } } }),
  entry({ event: "auth.login", event_kind: "auth", event_label: "登入", target_kind: null, target_id: null }),
];

function stubAudit(role: "owner" | "sales" = "owner") {
  return stubApi({
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role),
    "/api/v1/company/audit?limit=50": { items: ITEMS, next_cursor: null },
    "/api/v1/company/members": { members: [] },
    "/api/v1/company/engagements": {
      engagements: [
        { id: "e1", firm: { id: F1, name: "大明記帳事務所", tax_id: null }, status: "active", initiated_by: "firm", created_at: "2026-11-01T00:00:00Z", activated_at: "2026-11-01T00:00:00Z", ended_at: null },
      ],
      outgoing: [],
    },
    "/api/v1/crm/records?collection=customers&include_archived=true&limit=200": {
      items: [customer("c1", { name: "好客商行" }), customer("c2", { name: "新客戶" })],
      next_cursor: null,
    },
  });
}

describe("audit page", () => {
  it("writes plain sentences", async () => {
    stubAudit();
    const { wrapper } = await mountApp("/company/audit");
    const lines = wrapper.findAll("[data-testid=audit-sentence]").map((w) => w.text());
    expect(lines[0]).toBe("王小明（代表 大明記帳事務所）修改了客戶『好客商行』的電話");
    expect(lines[1]).toBe("陳美玲新增了客戶『新客戶』");
    expect(lines[2]).toBe("王小明修改了聯絡人的姓名、備註");
    expect(lines[3]).toBe("王小明變更了客戶『好客商行』的狀態");
    expect(lines[4]).toBe("王小明登入");
  });

  it("personal fields show changed without their content", async () => {
    stubAudit();
    const { wrapper } = await mountApp("/company/audit");
    const rows = wrapper.findAll("[data-testid=audit-row]");
    const contact = rows[2];
    await contact.get("[data-testid=audit-detail-toggle]").trigger("click");
    const detail = contact.get("[data-testid=audit-changes]").text();
    expect(detail).toContain("姓名：已變更");
    expect(detail).toContain("備註：舊 → 新");
    const phone = rows[0];
    await phone.get("[data-testid=audit-detail-toggle]").trigger("click");
    expect(phone.get("[data-testid=audit-changes]").text()).toContain("電話：已變更");
    expect(phone.text()).not.toContain("changed");
  });

  it("without permission there is no audit entry", async () => {
    const fetchMock = stubAudit("sales");
    const { wrapper, router } = await mountApp("/overview");
    expect(wrapper.get("nav.rail").text()).not.toContain("操作紀錄");
    expect(wrapper.find("a[href*='audit']").exists()).toBe(false);
    await router.push("/company/audit");
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(callsTo(fetchMock, "/api/v1/company/audit?limit=50", "GET")).toHaveLength(0);
  });

  it("owners see the audit entry", async () => {
    stubAudit();
    const { wrapper } = await mountApp("/overview");
    expect(wrapper.get("nav.rail").text()).toContain("操作紀錄");
  });

  it("filters by person and loads older entries", async () => {
    const fetchMock = stubAudit();
    const { wrapper } = await mountApp("/company/audit");
    fetchMock.mockClear();
    await wrapper.get("[data-testid=audit-filter-from]").setValue("2026-11-01");
    await wrapper.get("form").trigger("submit");
    await settle();
    const call = fetchMock.mock.calls.find((c) => String(c[0]).startsWith("/api/v1/company/audit?"));
    const url = new URL(String(call?.[0]), "http://x");
    expect(url.searchParams.get("from")).toBe(new Date("2026-11-01T00:00:00").toISOString());
    expect(url.searchParams.get("limit")).toBe("50");
  });

  it("filters by action with options taken from the loaded records", async () => {
    const fetchMock = stubAudit();
    const { wrapper } = await mountApp("/company/audit");
    const select = wrapper.get("[data-testid=audit-filter-event]");
    const values = select.findAll("option").map((o) => o.attributes("value"));
    // 第一項是「所有動作」，其餘是已載入紀錄中出現過的動作（不重複）
    expect(values).toEqual(["", "customer.update", "customer.create", "contact.update", "customer.archive", "auth.login"]);
    const labels = select.findAll("option").map((o) => o.text());
    expect(labels).toContain("修改客戶");
    expect(labels).toContain("登入");
    fetchMock.mockClear();
    await select.setValue("customer.create");
    await wrapper.get("form").trigger("submit");
    await settle();
    const call = fetchMock.mock.calls.find((c) => String(c[0]).startsWith("/api/v1/company/audit?"));
    const url = new URL(String(call?.[0]), "http://x");
    expect(url.searchParams.get("event")).toBe("customer.create");
    // 篩選後的結果較少，已選的動作仍留在選單中
    expect(wrapper.get("[data-testid=audit-filter-event]").findAll("option").map((o) => o.attributes("value"))).toContain("customer.update");
  });

  it("the person filter includes actors from the records, not only current members", async () => {
    stubAudit();
    const { wrapper } = await mountApp("/company/audit");
    const options = wrapper.get("[data-testid=audit-filter-account]").findAll("option");
    expect(options.map((o) => o.attributes("value"))).toEqual(["", "a9", "a2"]);
    expect(options.map((o) => o.text())).toContain("陳美玲");
  });

  it("system events read naturally", () => {
    const ctx = { firmName: () => null, targetName: () => null };
    expect(auditSentence(entry({ event: "company.switch", event_kind: "system", target_kind: "company", target_id: "x" }), ctx)).toBe("王小明進入了這家公司");
    expect(auditSentence(entry({ event: "company.accept", event_kind: "system", target_kind: "member", target_id: "a9" }), ctx)).toBe("王小明加入了這家公司");
  });

  it("action filter uses event_label", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner"),
      "/api/v1/company/audit?limit=50": {
        items: [
          entry({ event: "customer.archive", event_kind: "transition", event_label: "封存客戶", target_label: "客戶" }),
          entry({ event: "customer.restore", event_kind: "transition", event_label: "還原客戶", target_label: "客戶" }),
        ],
        next_cursor: null,
      },
      "/api/v1/company/members": { members: [] },
      "/api/v1/company/engagements": { engagements: [], outgoing: [] },
      "/api/v1/crm/records?collection=customers&include_archived=true&limit=200": {
        items: [customer("c1", { name: "好客商行" })],
        next_cursor: null,
      },
    });
    const { wrapper } = await mountApp("/company/audit");
    const options = wrapper.get("[data-testid=audit-filter-event]").findAll("option");
    expect(options.map((o) => o.attributes("value"))).toEqual(["", "customer.archive", "customer.restore"]);
    expect(options.slice(1).map((o) => o.text())).toEqual(["封存客戶", "還原客戶"]);
    const ctx = { firmName: () => null, targetName: () => "好客商行" };
    expect(auditSentence(entry({ event: "customer.archive", event_kind: "transition", event_label: "封存客戶" }), ctx)).toBe("王小明封存客戶『好客商行』");
    expect(wrapper.text()).toContain("王小明封存客戶『好客商行』");
  });

  it("target noun comes from target_label", () => {
    const ctx = { firmName: () => null, targetName: () => null };
    expect(auditSentence(entry({ event: "widget.create", event_kind: "create", target_kind: "widget", target_label: "小工具" }), ctx)).toBe("王小明新增了小工具");
  });

  it("sentence verbs follow event_kind", () => {
    const ctx = { firmName: () => null, targetName: () => null };
    expect(auditSentence(entry({ event_kind: "create", event: "contact.create", target_kind: "contact" }), ctx)).toBe("王小明新增了聯絡人");
    expect(auditSentence(entry({ event_kind: "auth", event: "auth.logout", event_label: "登出", target_kind: null }), ctx)).toBe("王小明登出");
    expect(auditSentence(entry({ actor: null, firm: { id: F1, name: null } }), ctx)).toBe("系統（代表 記帳事務所）修改了客戶");
  });
  it("coded change values use backend value_labels", () => {
    // 角色代碼的白話名稱由後端的 value_labels 給，前端不另存角色名稱（Ruling T13-roles）
    const e = entry({
      event: "company.member_update",
      target_kind: "member",
      changes: { roles: { from: ["sales"], to: ["sales", "warehouse"] } },
      value_labels: { sales: "業務（後端）", warehouse: "倉管（後端）" },
    });
    const [line] = changeLines(e as never);
    expect(line).toContain("業務（後端） → 業務（後端）、倉管（後端）");
    // 沒有名稱時照原樣顯示代碼
    const raw = changeLines(entry({ target_kind: "member", changes: { roles: { from: null, to: ["owner"] } } }) as never);
    expect(raw[0]).toContain("（空白） → owner");
  });
  it("system actor on behalf of", () => {
    const ctx = { firmName: () => null, targetName: () => null };
    const sys = { actor: null, actor_kind: "system", event: "store_sale.import", event_kind: "transition", event_label: "匯入門市銷售", target_kind: "store_sale", target_label: "門市銷售單" };
    expect(auditSentence(entry({ ...sys, on_behalf_of: { id: "a9", display_name: "王小明" } }), ctx)).toBe("系統（依王小明上傳的檔案）匯入門市銷售");
    expect(auditSentence(entry({ ...sys, on_behalf_of: null }), ctx)).toBe("系統匯入門市銷售");
    // API 金鑰身分：主詞是金鑰名稱
    const byKey = { ...sys, actor_kind: "api_key", event: "channel_order.accept", event_label: "接收官網訂單" };
    expect(auditSentence(entry({ ...byKey, api_key: { id: "k1", name: "官網" } }), ctx)).toBe("API 金鑰『官網』接收官網訂單");
    // 帳號本人的紀錄不受影響，即使帶了 on_behalf_of 以外的欄位
    expect(auditSentence(entry({ actor_kind: "account", on_behalf_of: null }), ctx)).toBe("王小明修改了客戶");
  });

  it("platform support viewed sentence", () => {
    const ctx = { firmName: () => null, targetName: () => "不該出現" };
    const viewed = {
      actor: null,
      actor_kind: "platform_operator",
      platform_operator: { id: "op1", display_name: "陳大文" },
      support_grant_id: 3,
      event: "support.viewed",
      event_kind: "support",
      event_label: "平台支援人員查看",
      target_kind: "shipment",
      target_label: "出貨單",
      target_id: "d1",
      changes: { route: "/api/v1/sales/shipments/{doc_id}", grant_id: 3, doc_no: "SH-202701-0012" },
    };
    expect(auditSentence(entry(viewed) as never, ctx)).toBe("平台支援人員 陳大文（依您的授權 #3）查看了出貨單 SH-202701-0012");
    // 路由、授權與單號已寫在句子裡，不列成欄位變動
    expect(changeLines(entry(viewed) as never)).toEqual([]);
    // 清單頁（沒有單號）與沒有登記目標的路由
    expect(auditSentence(entry({ ...viewed, target_id: null, changes: { route: "/api/v1/sales/shipments", grant_id: 3 } }) as never, ctx)).toBe(
      "平台支援人員 陳大文（依您的授權 #3）查看了出貨單",
    );
    expect(auditSentence(entry({ ...viewed, target_kind: null, target_label: null, target_id: null, changes: { route: "/api/v1/limits", grant_id: 3 } }) as never, ctx)).toBe(
      "平台支援人員 陳大文（依您的授權 #3）查看了資料",
    );
    // 被拒絕（例如下載檔案）
    const denied = { ...viewed, event: "support.denied", event_label: "平台支援人員查看被拒絕", changes: { ...viewed.changes, code: "support_read_only" } };
    expect(auditSentence(entry(denied) as never, ctx)).toBe("平台支援人員 陳大文（依您的授權 #3）試圖查看出貨單 SH-202701-0012，被拒絕");
  });
});
