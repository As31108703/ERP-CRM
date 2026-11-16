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
    last_locked_label: "11 月",
    next_period: "202612",
    close_step: 1,
    close_steps_total: 7,
    vat: { period: "11512", period_label: "11–12 月", status: "open", status_label: "尚未準備", due_date: "2027-01-15", days_left: 38 },
    overdue_entries: 0,
    extra: [],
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
          clients: [client(A, "好日子商行", accounting()), client(B, "好鄰居小吃", accounting({ extra: [{ key: "invoice_anomalies", label: "發票異常（後端）", count: 2 }] })), client(N, "沒有會計的公司", null)],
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
    expect(wrapper.get(`[data-testid=client-summary-${B}]`).text()).toBe("好鄰居小吃：待確認傳票 46、銀行未對 0、11 月已結帳、401（11–12 月）尚未準備，1 月 15 日截止、發票異常（後端） 2");
    // 沒有啟用會計的公司只顯示名稱
    expect(wrapper.find(`[data-testid=client-summary-${N}]`).exists()).toBe(false);
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("沒有會計的公司");
    // 只有一頁：沒有分頁
    expect(wrapper.find("[data-testid=clients-pager]").exists()).toBe(false);
  });

  it("last locked period label comes from the backend; nothing locked yet omits it", async () => {
    const C = "77777777-7777-4777-8777-777777777777";
    stubApi(
      firmRoutes({
        [`${CLIENTS_URL}?page=1`]: {
          clients: [
            client(A, "好日子商行", accounting({ last_locked: "202513", last_locked_label: "2025 決算調整期（後端）" })),
            client(B, "新開的店", accounting({ last_locked: null, last_locked_label: null, vat: null })),
            client(C, "第二家", accounting({ last_locked: "202612", last_locked_label: "12 月（後端）" })),
          ],
          outgoing: [],
          page: 1,
          pages: 1,
          sort: "name",
          sorts: SORTS,
        },
      }),
    );
    const { wrapper } = await mountApp(`/firm/${F1}`);
    expect(wrapper.get(`[data-testid=client-summary-${A}]`).text()).toBe("好日子商行：待確認傳票 46、銀行未對 0、2025 決算調整期（後端）已結帳、401（11–12 月）尚未準備，1 月 15 日截止");
    expect(wrapper.get(`[data-testid=client-summary-${B}]`).text()).toBe("新開的店：待確認傳票 46、銀行未對 0");
    expect(wrapper.get(`[data-testid=client-summary-${C}]`).text()).toContain("、12 月（後端）已結帳、");
  });

  it("switching to another firm starts again from page 1", async () => {
    const F2 = "88888888-8888-4888-8888-888888888888";
    const listOf = (n: number, name: string) => ({ clients: [client(A, name, accounting())], outgoing: [], page: n, pages: 2, sort: "name", sorts: SORTS });
    const fetchFn = stubApi(
      firmRoutes({
        "/api/v1/auth/me": session({ companies: [], firms: [FIRM, { ...FIRM, id: F2, name: "第二家事務所" }], active_company_id: null }),
        [`/api/v1/firm/${F2}`]: { ...FIRM_READ, firm: { ...FIRM_READ.firm, id: F2, name: "第二家事務所" } },
        [`${CLIENTS_URL}?page=1`]: listOf(1, "第一家第一頁"),
        [`${CLIENTS_URL}?sort=name&page=2`]: listOf(2, "第一家第二頁"),
        [`/api/v1/firm/${F2}/clients?page=1`]: { ...listOf(1, "第二家第一頁"), pages: 1 },
      }),
    );
    const { wrapper, router } = await mountApp(`/firm/${F1}`);
    await wrapper.get("[data-testid=clients-next]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("第一家第二頁");
    await router.push(`/firm/${F2}`);
    await settle();
    expect(callsTo(fetchFn, `/api/v1/firm/${F2}/clients?page=1`, "GET").length).toBeGreaterThan(0);
    expect(callsTo(fetchFn, `/api/v1/firm/${F2}/clients?sort=name&page=2`, "GET")).toHaveLength(0);
    expect(wrapper.get("[data-testid=clients-list]").text()).toContain("第二家第一頁");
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
        warnings: [
          item("v9", {
            reasons: [
              { code: "manual", label: "這是手動傳票（後端）" },
              { code: "rare_account", label: "這個科目過去一年很少用（後端）" },
            ],
            actions: [
              { verb: "review", label: "確認這張（後端）" },
              { verb: "adjust", label: "調整（後端）", to: "/erp/accounting/vouchers/v9" },
              { verb: "question", label: "詢問客戶（後端）" },
            ],
          }),
        ],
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

  it("bulk confirm counts what the backend confirmed and shows its warnings", async () => {
    // 整批確認時其中一張正在等客戶回覆：後端只確認 1 張，回應帶提醒（T20 M3）
    stubApi(
      companyBase("bookkeeper", {
        [REVIEW_URL]: REVIEW,
        [`POST ${API}/review`]: () =>
          json(200, { result: "1", warnings: [{ code: "review_skipped_question", label: "JV-v2 正在等客戶回覆，這次沒有確認（後端）" }] }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/review?period=${P}`);
    await wrapper.get("[data-testid=review-bulk-shipment]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=review-ok]").text()).toBe("出貨（後端）：已確認 1 張。");
    expect(wrapper.get("[data-testid=review-response-warning-review_skipped_question]").text()).toBe("JV-v2 正在等客戶回覆，這次沒有確認（後端）");
    // 不是錯誤：中性提示，不用警示角色
    const note = wrapper.get("[data-testid=review-response-warning-review_skipped_question]");
    expect(note.attributes("role")).toBe("status");
    expect(note.classes()).not.toContain("ppage__error");
  });

  it("a warned voucher is confirmed with its own backend action", async () => {
    const fetchFn = stubApi(companyBase("bookkeeper", { [REVIEW_URL]: REVIEW, [`POST ${API}/review`]: () => json(200, { result: null }) }));
    const { wrapper } = await mountApp(`/erp/accounting/review?period=${P}`);
    const one = wrapper.get("[data-testid=review-action-review-v9]");
    expect(one.text()).toBe("確認這張（後端）");
    await one.trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/review`)[0])).toEqual({ voucher_ids: ["v9"] });
    // 不會打開詢問
    expect(wrapper.find("[data-testid=review-ask]").exists()).toBe(false);
  });

  it("no review action means no confirm buttons", async () => {
    const noReview = {
      ...REVIEW,
      actions: [],
      groups: REVIEW.groups.map((g) => ({ ...g, warnings: g.warnings.map((w) => ({ ...w, actions: (w.actions as { verb: string }[]).filter((a) => a.verb !== "review") })) })),
    };
    stubApi(companyBase("bookkeeper", { [REVIEW_URL]: noReview }));
    const { wrapper } = await mountApp(`/erp/accounting/review?period=${P}`);
    expect(wrapper.find("[data-testid=review-bulk-shipment]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=review-action-review-v9]").exists()).toBe(false);
  });

  it("period choices come from the backend (including the adjustment period)", async () => {
    stubApi(
      companyBase("bookkeeper", {
        [`${API}/review`]: { ...REVIEW, periods: [{ value: "202513", label: "2025 決算調整期（後端）" }, { value: P, label: "2026 年 11 月（後端）" }] },
        [`${API}/review?period=202513`]: { ...REVIEW, period: "202513", period_label: "2025 決算調整期（後端）", groups: [] },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/review");
    const select = wrapper.get("[data-testid=review-period]");
    expect(select.findAll("option").map((o) => o.text())).toEqual(["2025 決算調整期（後端）", "2026 年 11 月（後端）"]);
    // 沒指定期間時用後端回的期間
    expect((select.element as HTMLSelectElement).value).toBe(P);
    await select.setValue("202513");
    await settle();
    expect(router.currentRoute.value.query.period).toBe("202513");
    expect(wrapper.get("[data-testid=review-empty]").text()).toContain("2025 決算調整期（後端）");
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
