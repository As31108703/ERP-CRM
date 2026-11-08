import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, F1, roleView } from "./prodHarness";
import "../src/modules/firm/ClientsHomePage.vue";
import "../src/modules/accounting/production/ReviewPage.vue";
import "../src/modules/company/ProductionHomePage.vue";

beforeEach(() => {
  resetClient();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";
const FIRM = { id: F1, name: "大明記帳事務所", tax_id: null, role: "firm_owner" };
const FIRM_READ = {
  firm: { id: F1, name: "大明記帳事務所", tax_id: null, created_at: "2026-11-01T00:00:00Z" },
  role: "firm_owner",
  members: [],
  invitations: [],
};
const CLIENTS_URL = `/api/v1/firm/${F1}/clients`;
const SORTS = [
  { value: "name", label: "依名稱（後端）" },
  { value: "deadline", label: "截止日最近（後端）" },
  { value: "pending", label: "待處理最多（後端）" },
];

type Obj = Record<string, unknown>;
function accounting(over: Obj = {}): Obj {
  return {
    pending_review: 46,
    open_questions: 0,
    posting_failed: 0,
    bank_unmatched: 0,
    last_locked: "202611",
    next_period: "202612",
    close_step: 1,
    close_steps_total: 7,
    vat: { period: "11512", period_label: "11–12 月", status: "open", status_label: "尚未準備", due_date: "2027-01-15", days_left: 38 },
    overdue_entries: 0,
    extra: {},
    ...over,
  };
}
function client(id: string, name: string, acc: Obj | null): Obj {
  return {
    engagement_id: `e-${id}`,
    company_id: id,
    name,
    tax_id: "04595257",
    engagement_status: "active",
    initiated_by: "firm",
    created_at: "2026-11-01T00:00:00Z",
    activated_at: "2026-11-02T00:00:00Z",
    assignees: [],
    accounting: acc,
  };
}
const A = "44444444-4444-4444-8444-444444444444";
const B = "55555555-5555-4555-8555-555555555555";
const N = "66666666-6666-4666-8666-666666666666";

function firmRoutes(over: Obj = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session({ companies: [], firms: [FIRM], active_company_id: null }),
    [`/api/v1/firm/${F1}`]: FIRM_READ,
    ...over,
  };
}

describe("bookkeeper client list", () => {
  it("client row sentence", async () => {
    stubApi(
      firmRoutes({
        [`${CLIENTS_URL}?page=1`]: {
          clients: [client(A, "好日子商行", accounting()), client(B, "好鄰居小吃", accounting({ extra: { 發票異常: 2 } })), client(N, "沒有會計的公司", null)],
          outgoing: [],
          page: 1,
          pages: 1,
          sort: "name",
          sorts: SORTS,
        },
      }),
    );
    const { wrapper } = await mountApp(`/firm/${F1}`);
    expect(wrapper.get(`[data-testid=client-summary-${A}]`).text()).toBe("好日子商行：待確認傳票 46、銀行未對 0、11 月已結帳、401（11–12 月）尚未準備，1 月 15 日截止");
    expect(wrapper.get(`[data-testid=client-summary-${B}]`).text()).toBe("好鄰居小吃：待確認傳票 46、銀行未對 0、11 月已結帳、401（11–12 月）尚未準備，1 月 15 日截止、發票異常 2");
    // 沒有啟用會計的公司只顯示名稱
    expect(wrapper.find(`[data-testid=client-summary-${N}]`).exists()).toBe(false);
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("沒有會計的公司");
    // 只有一頁：沒有分頁
    expect(wrapper.find("[data-testid=clients-pager]").exists()).toBe(false);
  });

  it("sort and paging", async () => {
    const page = (sort: string, n: number, name: string) => ({
      clients: [client(A, name, accounting())],
      outgoing: [],
      page: n,
      pages: 2,
      sort,
      sorts: SORTS,
    });
    const fetchFn = stubApi(
      firmRoutes({
        [`${CLIENTS_URL}?page=1`]: page("name", 1, "第一頁公司"),
        [`${CLIENTS_URL}?sort=deadline&page=1`]: page("deadline", 1, "截止日最近的公司"),
        [`${CLIENTS_URL}?sort=deadline&page=2`]: page("deadline", 2, "第二頁公司"),
      }),
    );
    const { wrapper } = await mountApp(`/firm/${F1}`);
    // 排序名稱來自後端
    const sorts = wrapper.get("[data-testid=clients-sort]").findAll("button");
    expect(sorts.map((b) => b.text())).toEqual(SORTS.map((s) => s.label));
    expect(wrapper.get("[data-testid=clients-sort-name]").attributes("aria-pressed")).toBe("true");
    await wrapper.get("[data-testid=clients-sort-deadline]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${CLIENTS_URL}?sort=deadline&page=1`, "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("截止日最近的公司");
    expect(wrapper.get("[data-testid=clients-page]").text()).toBe("第 1 / 2 頁");
    await wrapper.get("[data-testid=clients-next]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${CLIENTS_URL}?sort=deadline&page=2`, "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("第二頁公司");
    expect(wrapper.get("[data-testid=clients-next]").attributes("disabled")).toBeDefined();
  });
});

function companyBase(role: Parameters<typeof roleView>[0] = "bookkeeper", over: Obj = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": { item_types: [] },
    ...over,
  };
}

describe("voucher review", () => {
  const P = "202611";
  const REVIEW_URL = `${API}/review?period=${P}`;
  const item = (id: string, over: Obj = {}): Obj => ({
    voucher_id: id,
    doc_no: `JV-${id}`,
    voucher_date: "2026-11-05",
    summary: `傳票 ${id} 的摘要（後端）`,
    amount: 10500,
    actions: [
      { verb: "adjust", label: "調整（後端）", to: `/erp/accounting/vouchers/${id}` },
      { verb: "question", label: "詢問客戶（後端）" },
    ],
    ...over,
  });
  const REVIEW = {
    period: P,
    period_label: "2026 年 11 月",
    groups: [
      { source_group: "shipment", label: "出貨（後端）", clean_ids: ["v1", "v2"], items: [item("v1"), item("v2")], warnings: [] },
      {
        source_group: "manual",
        label: "手動（後端）",
        clean_ids: [],
        items: [],
        warnings: [item("v9", { reasons: [{ code: "manual", label: "這是手動傳票（後端）" }, { code: "rare_account", label: "這個科目過去一年很少用（後端）" }] })],
      },
    ],
    actions: [{ verb: "review", label: "整批確認" }],
  };

  it("review warnings first and bulk confirm", async () => {
    const fetchFn = stubApi(
      companyBase("bookkeeper", {
        [REVIEW_URL]: REVIEW,
        [`POST ${API}/review`]: () => json(200, { result: null }),
        [`POST ${API}/questions`]: () => json(200, { result: "q1" }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/review?period=${P}`);
    const page = wrapper.get("[data-testid=page-review]");
    // 警示群組排在第一，並列出原因
    const sections = page.findAll("section");
    expect(sections[0].attributes("data-testid")).toBe("review-warnings");
    const warn = page.get("[data-testid=review-warning-v9]");
    expect(warn.get("[data-testid=review-reasons]").text()).toContain("這是手動傳票（後端）");
    expect(warn.get("[data-testid=review-reasons]").text()).toContain("這個科目過去一年很少用（後端）");
    // 「調整」連到傳票頁（Task 8 的調整在那裡）
    expect(warn.get("[data-testid=review-action-adjust-v9]").attributes("href")).toBe("/erp/accounting/vouchers/v9");
    // 每組整批確認：送該組的 clean_ids
    expect(page.find("[data-testid=review-bulk-manual]").exists()).toBe(false);
    const bulk = page.get("[data-testid=review-bulk-shipment]");
    expect(bulk.text()).toContain("整批確認");
    await bulk.trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/review`)[0])).toEqual({ voucher_ids: ["v1", "v2"] });
    // 詢問客戶
    await page.get("[data-testid=review-action-question-v1]").trigger("click");
    await settle();
    await page.get("[data-testid=review-ask]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${API}/questions`)).toHaveLength(0);
    await page.get("[data-testid=review-ask-text]").setValue("這筆 8,000 元的支出是什麼？");
    await page.get("[data-testid=review-ask]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/questions`)[0])).toEqual({ voucher_id: "v1", text: "這筆 8,000 元的支出是什麼？" });
  });

  it("no review action means no confirm buttons", async () => {
    stubApi(companyBase("bookkeeper", { [REVIEW_URL]: { ...REVIEW, actions: [] } }));
    const { wrapper } = await mountApp(`/erp/accounting/review?period=${P}`);
    expect(wrapper.find("[data-testid=review-bulk-shipment]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=review-one-v9]").exists()).toBe(false);
  });
});

describe("company home", () => {
  it("company home shows bookkeeper question", async () => {
    const fetchFn = stubApi(
      companyBase("owner", {
        [`${API}/dashboard`]: { labels: {}, sentences: {} },
        [`${API}/reminders`]: [{ code: "vat_due", label: "401（11–12 月）還沒申報，1 月 15 日截止，還有 8 天（後端）", to: "/erp/accounting/vat/11512" }],
        [`${API}/questions?status=open`]: {
          items: [
            {
              id: "q1",
              text: "這筆 8,000 元的支出是什麼？",
              asked_by_label: "大明記帳事務所 林小華（後端）",
              link: { label: "JV-202611-0012", to: "/erp/accounting/vouchers/v1" },
              replies: [],
              actions: [{ verb: "reply", label: "回覆記帳士（後端）" }],
            },
          ],
        },
        [`POST ${API}/questions/q1/reply`]: () => json(200, { result: "q2" }),
      }),
    );
    const { wrapper } = await mountApp("/overview");
    const panel = wrapper.get("[data-testid=home-questions]");
    expect(panel.get("[data-testid=question-text]").text()).toBe("記帳士問：這筆 8,000 元的支出是什麼？");
    // 營業稅截止提醒（何時提醒由後端決定）
    const reminder = wrapper.get("[data-testid=home-reminder-vat_due]");
    expect(reminder.text()).toBe("401（11–12 月）還沒申報，1 月 15 日截止，還有 8 天（後端）");
    expect(reminder.get("a").attributes("href")).toBe("/erp/accounting/vat/11512");
    // 回覆
    await panel.get("[data-testid=question-reply-q1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=question-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${API}/questions/q1/reply`)).toHaveLength(0);
    await wrapper.get("[data-testid=question-reply-text]").setValue("是 11 月的茶葉進貨");
    await wrapper.get("[data-testid=question-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/questions/q1/reply`)[0])).toEqual({ text: "是 11 月的茶葉進貨" });
    expect(wrapper.get("[data-testid=question-ok]").text()).toBe("已回覆記帳士。");
  });

  it("company without accounting does not read questions or reminders", async () => {
    const fetchFn = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": session(),
      "/api/v1/workspace/view": roleView("owner", C1, "csrf-view", ["crm"]),
    });
    const { wrapper } = await mountApp("/overview");
    expect(wrapper.find("[data-testid=page-production-home]").exists()).toBe(true);
    expect(callsTo(fetchFn, `${API}/questions?status=open`, "GET")).toHaveLength(0);
    expect(callsTo(fetchFn, `${API}/reminders`, "GET")).toHaveLength(0);
  });
});
