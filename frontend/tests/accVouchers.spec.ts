import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccountOut } from "../src/api/types";
import { useVoucherView } from "../src/modules/accounting/production/components/useVoucherView";
import { invalidateChart } from "../src/modules/accounting/production/components/useChart";
import DocVouchersPanel from "../src/modules/accounting/production/DocVouchersPanel.vue";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { docOut } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { hold } from "./quiet";
import { ACC_MODULES, C1, roleView } from "./prodHarness";

beforeEach(() => {
  resetClient();
  invalidateChart();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";

function acc(code: string, name: string, over: Partial<AccountOut> = {}): AccountOut {
  return {
    id: `a-${code}`,
    code,
    name,
    parent_id: null,
    category: "asset",
    category_label: "資產（後端）",
    normal_side: "debit",
    postable: true,
    allows_children: true,
    system_roles: [],
    system_role: null,
    cost_class: null,
    requires_party: false,
    explanation: null,
    archived: false,
    template_code: code,
    balance: 0,
    row_version: 1,
    ...over,
  };
}

const CHART = {
  items: [
    acc("1111", "庫存現金", { system_roles: ["cash"], system_role: "cash", explanation: "店裡收銀機和保險箱的現金" }),
    acc("1113", "銀行存款", { postable: false }),
    acc("1113-01", "台北富邦活存", { parent_id: "a-1113", template_code: null }),
    acc("1191", "應收帳款", { system_roles: ["ar"], system_role: "ar", requires_party: true, explanation: "客戶買了東西、還沒付的錢" }),
    acc("2204", "銷項稅額", { category: "liability", normal_side: "credit", explanation: "向客戶代收、要繳給國稅局的營業稅" }),
    acc("4111", "銷貨收入", { category: "revenue", normal_side: "credit", explanation: "賣東西賺到的錢（未稅）" }),
    acc("6112", "租金支出", { category: "expense", explanation: "店面、倉庫的房租" }),
  ],
};

const BANKS = {
  items: [{ id: "b1", bank_code: "012", branch_code: null, account_no: "123456789012", display_name: "台北富邦活存", account_id: "a-1113-01", account_code: "1113-01", opening_date: null, archived_at: null, row_version: 1 }],
};

const SUMMARY = "出貨單 SO-202611-0001 出貨給好客商行，還沒收錢：記一筆應收帳款 10,500 元，其中銷貨收入 10,000 元、銷項稅額 500 元";

function voucher(over: Record<string, unknown> = {}) {
  return {
    id: "v1",
    doc_no: "JV-202611-0001",
    voucher_date: "2026-11-05",
    period: "202611",
    kind: "auto",
    kind_label: "自動傳票（後端）",
    display_type: "轉帳",
    status: "posted",
    status_label: "已過帳（後端）",
    review_status: "pending",
    review_status_label: "待確認（後端）",
    summary: SUMMARY,
    total: 10500,
    source_doc_no: "SO-202611-0001",
    warnings: [],
    lines: [
      { seq: 1, account: { id: "a-1191", code: "1191", name: "應收帳款", explanation: "客戶買了東西、還沒付的錢" }, debit: 10500, credit: 0, party: { kind: "customer", id: "c1", name: "好客商行" }, memo: null, invoice_no: null, due_date: "2026-12-31" },
      { seq: 2, account: { id: "a-4111", code: "4111", name: "銷貨收入", explanation: "賣東西賺到的錢（未稅）" }, debit: 0, credit: 10000, party: null, memo: null, invoice_no: null, due_date: null },
      { seq: 3, account: { id: "a-2204", code: "2204", name: "銷項稅額", explanation: "向客戶代收、要繳給國稅局的營業稅" }, debit: 0, credit: 500, party: null, memo: null, invoice_no: null, due_date: null },
    ],
    money_flow: { effect: "好客商行欠我們 10,500 元", because: ["賣了貨 10,000 元", "代收營業稅 500 元"] },
    prepared_by: { kind: "system", name: "系統（代表 王小明）", on_behalf_of_name: "王小明", original_actor_name: "王小明" },
    prepared_at: "2026-11-05T02:00:00Z",
    posted_by_name: "系統（代表 王小明）",
    posted_at: "2026-11-05T02:00:00Z",
    reviewed_by_name: null,
    reviewed_at: null,
    reverses: null,
    reversed_by: null,
    correction_of: null,
    adjusted: null,
    source_link: { kind: "sal_shipment", id: "s1", doc_no: "SO-202611-0001" },
    row_version: 2,
    next_action: null,
    secondary_actions: [
      { verb: "reverse", label: "沖回" },
      { verb: "adjust", label: "調整" },
    ],
    ...over,
  };
}

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}, modules = ACC_MODULES, navOpen: string[] = []) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", modules, navOpen),
    "/api/v1/erp/options": { item_types: [] },
    [`${API}/accounts`]: CHART,
    [`${API}/bank-accounts`]: BANKS,
    ...over,
  };
}

/** 記帳士：後端的 nav_open_groups 含「accounting」（預設看借貸分錄）。 */
function books(over: Record<string, unknown> = {}) {
  return base("bookkeeper", over, ACC_MODULES, ["accounting"]);
}

const err = (status: number, code: string, message: string, detail?: Record<string, unknown>) => () =>
  json(status, { error: { code, message, ...(detail ? { detail } : {}) } });

describe("vouchers", () => {
  it("default view by role", async () => {
    // 依後端的 nav_open_groups（含 accounting 的人預設看借貸分錄），不看角色鍵
    expect(useVoucherView([])).toBe("flow");
    expect(useVoucherView(undefined)).toBe("flow");
    expect(useVoucherView(["accounting"])).toBe("entries");

    stubApi(base("owner", { [`${API}/vouchers/v1`]: voucher() }));
    let { wrapper } = await mountApp("/erp/accounting/vouchers/v1");
    const page = wrapper.get("[data-testid=page-acc-voucher]");
    expect(page.get("[data-testid=voucher-flow]").text()).toBe("好客商行欠我們 10,500 元 ← 因為賣了貨 10,000 元、代收營業稅 500 元");
    expect(page.text()).not.toContain("借方");
    expect(page.find("[data-testid=voucher-entries]").exists()).toBe(false);
    // 系統製單照登後端的文字
    expect(page.get("[data-testid=voucher-prepared]").text()).toContain("系統（代表 王小明）");
    // 切到借貸分錄
    await page.get("[data-testid=voucher-view-entries]").trigger("click");
    expect(page.find("[data-testid=voucher-entries]").exists()).toBe(true);
    wrapper.unmount();

    resetClient();
    stubApi(books({ [`${API}/vouchers/v1`]: voucher() }));
    ({ wrapper } = await mountApp("/erp/accounting/vouchers/v1"));
    const table = wrapper.get("[data-testid=voucher-entries]");
    expect(table.text()).toContain("借方");
    const row = table.get("[data-testid=voucher-line-1]");
    expect(row.text()).toContain("1191 應收帳款");
    expect(row.text()).toContain("客戶買了東西、還沒付的錢");
    expect(row.text()).toContain("好客商行");
    expect(table.get("[data-testid=voucher-line-3]").text()).toContain("向客戶代收、要繳給國稅局的營業稅");
    expect(wrapper.find("[data-testid=voucher-flow]").exists()).toBe(false);
  });

  it("summary is first line", async () => {
    stubApi(base("owner", { [`${API}/vouchers/v1`]: voucher() }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v1");
    const page = wrapper.get("[data-testid=page-acc-voucher]");
    expect(page.find("p").text()).toBe(SUMMARY);
  });

  it("buttons come from backend actions", async () => {
    stubApi(books({ [`${API}/vouchers/v1`]: voucher({ secondary_actions: [] }) }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v1");
    expect(wrapper.find("[data-testid=voucher-action-reverse]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=voucher-action-adjust]").exists()).toBe(false);
  });

  it("simple mode builds two lines", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`POST ${API}/vouchers`]: { result: "v9" },
        [`POST ${API}/vouchers/v9/post`]: { result: "v9" },
        [`${API}/vouchers/v9`]: voucher({ id: "v9", kind: "manual", source_link: null }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/vouchers/new");
    // 老闆預設「我不懂借貸」模式
    expect(wrapper.find("[data-testid=simple-form]").exists()).toBe(true);
    await wrapper.get("[data-testid=simple-source-kind-bank]").trigger("change");
    await wrapper.get("[data-testid=simple-source-bank]").setValue("b1");
    await wrapper.get("[data-testid=simple-use-opt-6112]").trigger("click");
    await wrapper.get("[data-testid=simple-amount]").setValue("21,000");
    await wrapper.get("[data-testid=simple-summary]").setValue("11 月店面房租");
    await wrapper.get("[data-testid=simple-post]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, `${API}/vouchers`);
    const body = bodyOf(post) as { summary: string; voucher_date: string; lines: Record<string, unknown>[] };
    expect(body.summary).toBe("11 月店面房租");
    expect(body.voucher_date).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(body.lines).toEqual([
      { account_id: "a-6112", debit: 21000, credit: 0 },
      { account_id: "a-1113-01", debit: 0, credit: 21000 },
    ]);
    expect(callsTo(fetchMock, `${API}/vouchers/v9/post`)).toHaveLength(1);
    expect(router.currentRoute.value.fullPath).toBe("/erp/accounting/vouchers/v9");
  });

  it("adjust requires reason and locks auto amounts", async () => {
    const fetchMock = stubApi(base("owner", { [`${API}/vouchers/v1`]: voucher(), [`POST ${API}/vouchers/v1/adjust`]: { result: "v3" } }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v1");
    await wrapper.get("[data-testid=voucher-action-adjust]").trigger("click");
    const panel = wrapper.get("[data-testid=voucher-adjust]");
    for (const i of [0, 1, 2]) {
      expect(panel.get(`[data-testid=adjust-lines-debit-${i}]`).attributes("disabled")).toBeDefined();
      expect(panel.get(`[data-testid=adjust-lines-credit-${i}]`).attributes("disabled")).toBeDefined();
    }
    const locked = panel.get("[data-testid=adjust-locked]");
    expect(locked.text()).toContain("金額錯誤請到原單據作廢或開反向單據");
    expect(locked.get("a").attributes("href")).toBe("/erp/sales/shipments/s1");
    await panel.get("[data-testid=adjust-submit]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/vouchers/v1/adjust`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=adjust-error]").text()).toContain("請填寫調整原因");
    // 填了原因才送出，金額照原樣
    await panel.get("[data-testid=adjust-reason]").setValue("客戶改由總公司付款");
    await panel.get("[data-testid=adjust-submit]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `${API}/vouchers/v1/adjust`);
    const body = bodyOf(call) as { reason: string; lines: Record<string, unknown>[] };
    expect(body.reason).toBe("客戶改由總公司付款");
    expect(body.lines[0]).toMatchObject({ account_id: "a-1191", debit: 10500, credit: 0, party_kind: "customer", party_id: "c1" });
    expect(body.lines[2]).toMatchObject({ account_id: "a-2204", debit: 0, credit: 500 });
  });

  it("period locked error offers next month", async () => {
    const message = "11 月已經結帳（記帳士 王小明，12/05）。要補記 11 月的傳票，請先請他重新開啟 11 月；或把這張傳票的日期改到 12 月";
    stubApi(
      base("owner", {
        [`POST ${API}/vouchers`]: { result: "v9" },
        [`POST ${API}/vouchers/v9/post`]: err(409, "period_locked", message),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/vouchers/new");
    await wrapper.get("[data-testid=simple-source-kind-cash]").trigger("change");
    await wrapper.get("[data-testid=simple-use-opt-6112]").trigger("click");
    await wrapper.get("[data-testid=simple-amount]").setValue("21000");
    await wrapper.get("[data-testid=simple-summary]").setValue("房租");
    await wrapper.get("[data-testid=simple-post]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=voucher-new-error-message]").text()).toBe(message);
    // 草稿已存好，可以打開去改日期
    expect(wrapper.get("[data-testid=voucher-new-draft]").attributes("href")).toBe("/erp/accounting/vouchers/v9");
    expect(router.currentRoute.value.fullPath).toBe("/erp/accounting/vouchers/new");
  });

  it("entries mode sends debit and credit lines", async () => {
    const fetchMock = stubApi(books({ [`POST ${API}/vouchers`]: { result: "v9" }, [`${API}/vouchers/v9`]: voucher({ id: "v9", status: "draft" }) }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/new");
    expect(wrapper.find("[data-testid=simple-form]").exists()).toBe(false);
    await wrapper.get("[data-testid=new-lines-pick-0]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=new-lines-picker-opt-6112]").trigger("click");
    await wrapper.get("[data-testid=new-lines-debit-0]").setValue("1,000");
    await wrapper.get("[data-testid=new-lines-pick-1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=new-lines-picker-opt-1111]").trigger("click");
    await wrapper.get("[data-testid=new-lines-credit-1]").setValue("1000");
    await wrapper.get("[data-testid=new-summary]").setValue("零用金付房租");
    await wrapper.get("[data-testid=new-draft]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, `${API}/vouchers`);
    expect((bodyOf(post) as { lines: unknown[] }).lines).toEqual([
      { account_id: "a-6112", debit: 1000, credit: 0 },
      { account_id: "a-1111", debit: 0, credit: 1000 },
    ]);
  });

  it("posting pending actions", async () => {
    const fetchMock = stubApi(
      books({
        [`${API}/posting/pending`]: {
          items: [
            {
              event_id: 101,
              seq: 1,
              event_type: "sales.shipment_posted",
              event_type_label: "出貨（後端）",
              doc_kind: "sal_shipment",
              doc_id: "s1",
              doc_no: "SO-202611-0001",
              occurred_on: "2026-11-28",
              code: "period_locked",
              message: "11 月已經結帳（記帳士 王小明，12/05）。要補 11 月的單據，請聯絡記帳士重新開啟 11 月",
              attempts: 1,
              age_days: 3,
              actions: [
                { verb: "first_open", label: "改記在第一個未結帳月份" },
                { verb: "reopen_month", label: "重新開啟月份", to: "/erp/accounting/closing" },
              ],
            },
            {
              event_id: 102,
              seq: 1,
              event_type: "retail.store_sale_posted",
              event_type_label: "門市銷售（後端）",
              doc_kind: "rtl_store_sale",
              doc_id: "r1",
              doc_no: "RS-202611-0003",
              occurred_on: "2026-11-29",
              code: "event_incomplete",
              message: "門市銷售的收款合計和銷售金額不同",
              attempts: 2,
              age_days: 1,
              actions: [{ verb: "complete_manually", label: "手動完成這張傳票" }],
            },
          ],
        },
        [`POST ${API}/posting/retry`]: { result: "v5" },
        [`POST ${API}/posting/complete-manually`]: { result: "v7" },
        [`${API}/vouchers/v7`]: voucher({ id: "v7", status: "draft", doc_no: null }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/posting-pending");
    const locked = wrapper.get("[data-testid=pending-101]");
    expect(locked.text()).toContain("11 月已經結帳");
    expect(locked.get("[data-testid=pending-101-first_open]").text()).toBe("改記在第一個未結帳月份");
    expect(locked.get("[data-testid=pending-101-reopen_month]").text()).toBe("重新開啟月份");
    expect(locked.get("[data-testid=pending-101-reopen_month]").attributes("href")).toBe("/erp/accounting/closing");
    expect(locked.find("[data-testid=pending-101-complete_manually]").exists()).toBe(false);
    expect(locked.get("[data-testid=pending-101-doc]").attributes("href")).toBe("/erp/sales/shipments/s1");
    await locked.get("[data-testid=pending-101-first_open]").trigger("click");
    await settle();
    const [retry] = callsTo(fetchMock, `${API}/posting/retry`);
    expect(bodyOf(retry)).toEqual({ event_id: 101, post_to: "first_open" });

    const incomplete = wrapper.get("[data-testid=pending-102]");
    expect(incomplete.get("[data-testid=pending-102-complete_manually]").text()).toBe("手動完成這張傳票");
    await incomplete.get("[data-testid=pending-102-complete_manually]").trigger("click");
    await settle();
    const [manual] = callsTo(fetchMock, `${API}/posting/complete-manually`);
    expect(bodyOf(manual)).toEqual({ event_id: 102 });
    expect(router.currentRoute.value.fullPath).toBe("/erp/accounting/vouchers/v7");
  });

  it("doc page shows generated vouchers", async () => {
    const list = `${API}/vouchers?source_doc_kind=sal_shipment&source_doc_id=s1`;
    let fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", { status: "posted" }),
        [list]: { items: [voucher({ summary: "出貨給好客商行" })], next_cursor: null },
      }),
    );
    let { wrapper } = await mountApp("/erp/sales/shipments/s1");
    // 收合時不讀取；展開「更多」才讀
    expect(wrapper.find("[data-testid=doc-vouchers]").exists()).toBe(false);
    expect(callsTo(fetchMock, list, "GET")).toHaveLength(0);
    const more = wrapper.get("[data-testid=doc-more]");
    (more.element as HTMLDetailsElement).open = true;
    await more.trigger("toggle");
    await settle();
    const panel = wrapper.get("[data-testid=doc-vouchers]");
    expect(panel.text()).toContain("這張單據產生的傳票");
    expect(panel.text()).toContain("JV-202611-0001");
    expect(panel.get("a").attributes("href")).toBe("/erp/accounting/vouchers/v1");
    expect(callsTo(fetchMock, list, "GET")).toHaveLength(1);
    wrapper.unmount();

    resetClient();
    fetchMock = stubApi(base("warehouse", { "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", { status: "posted" }), [list]: { items: [] } }));
    ({ wrapper } = await mountApp("/erp/sales/shipments/s1"));
    expect(wrapper.find("[data-testid=doc-sal_shipment]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=doc-vouchers]").exists()).toBe(false);
    expect(callsTo(fetchMock, list, "GET")).toHaveLength(0);
  });

  it("doc vouchers panel shows empty state", async () => {
    stubApi({ [`${API}/vouchers?source_doc_kind=pur_receipt&source_doc_id=p1`]: { items: [], next_cursor: null } });
    const wrapper = mount(DocVouchersPanel, { props: { docKind: "pur_receipt", docId: "p1" }, global: { stubs: { RouterLink: true } } });
    await settle();
    expect(wrapper.text()).toContain("沒有這張單據產生的傳票");
  });

  it("voucher list filters and links", async () => {
    const fetchMock = stubApi(
      books({
        [`${API}/vouchers?limit=50`]: { items: [voucher()], next_cursor: null, create_actions: [{ verb: "create", label: "新增傳票" }] },
        [`${API}/vouchers?period=202611&limit=50`]: { items: [], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers");
    const row = wrapper.get("[data-testid=voucher-row-v1]");
    expect(row.text()).toContain("JV-202611-0001");
    expect(row.text()).toContain("已過帳（後端）");
    expect(row.text()).toContain("10,500");
    expect(row.get("a").attributes("href")).toBe("/erp/accounting/vouchers/v1");
    expect(wrapper.get("[data-testid=voucher-create]").attributes("href")).toBe("/erp/accounting/vouchers/new");
    await wrapper.get("[data-testid=voucher-filter-period]").setValue("2026-11");
    await wrapper.get("[data-testid=voucher-filter]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/vouchers?period=202611&limit=50`, "GET")).toHaveLength(1);
  });

  it("voucher list reads ?period=&status= and offers backend periods including yyyy13", async () => {
    const PERIODS = [
      { value: "202601", label: "2026 年 1 月（後端）" },
      { value: "202513", label: "2025 年決算調整期（後端）" },
      { value: "202512", label: "2025 年 12 月（後端）" },
    ];
    const fetchMock = stubApi(
      books({
        [`${API}/vouchers?period=202513&status=draft&limit=50`]: { items: [voucher({ id: "v5", status: "draft" })], next_cursor: null, periods: PERIODS },
        [`${API}/vouchers?period=202512&status=draft&limit=50`]: { items: [], next_cursor: null, periods: PERIODS },
        "/api/v1/erp/options": { item_types: [], voucher_statuses: [{ value: "draft", label: "草稿（後端）" }, { value: "posted", label: "已過帳（後端）" }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers?period=202513&status=draft");
    expect(callsTo(fetchMock, `${API}/vouchers?period=202513&status=draft&limit=50`, "GET")).toHaveLength(1);
    const select = wrapper.get("[data-testid=voucher-filter-period]");
    expect(select.element.tagName).toBe("SELECT");
    expect(select.findAll("option").map((o) => o.text())).toEqual(["全部", "2026 年 1 月（後端）", "2025 年決算調整期（後端）", "2025 年 12 月（後端）"]);
    expect((select.element as HTMLSelectElement).value).toBe("202513");
    expect((wrapper.get("[data-testid=voucher-filter-status]").element as HTMLSelectElement).value).toBe("draft");
    await select.setValue("202512");
    await wrapper.get("[data-testid=voucher-filter]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/vouchers?period=202512&status=draft&limit=50`, "GET")).toHaveLength(1);
  });

  it("new voucher takes the period from backend options and ?period=", async () => {
    const OPTIONS = [
      { value: "", label: "跟傳票日期同一個月（後端）" },
      { value: "202513", label: "2025 年決算調整期（後端）", voucher_date: "2025-12-31" },
    ];
    const fetchMock = stubApi(
      books({
        [`${API}/voucher-periods`]: { items: OPTIONS },
        [`POST ${API}/vouchers`]: { result: "v9" },
        [`${API}/vouchers/v9`]: voucher({ id: "v9", status: "draft" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers/new?period=202513");
    await settle();
    const select = wrapper.get("[data-testid=new-period]");
    expect(select.findAll("option").map((o) => o.text())).toEqual(["跟傳票日期同一個月（後端）", "2025 年決算調整期（後端）"]);
    expect((select.element as HTMLSelectElement).value).toBe("202513");
    // 選了決算調整期：不能選日期，顯示固定的年度最後一天
    expect(wrapper.find("[data-testid=new-date]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=new-fixed-date]").text()).toContain("2025-12-31");
    // 改成一般月份時日期欄回來，再選回決算調整期
    await select.setValue("");
    expect(wrapper.find("[data-testid=new-fixed-date]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=new-date]").exists()).toBe(true);
    await select.setValue("202513");
    await wrapper.get("[data-testid=new-lines-pick-0]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=new-lines-picker-opt-6112]").trigger("click");
    await wrapper.get("[data-testid=new-lines-debit-0]").setValue("12,000");
    await wrapper.get("[data-testid=new-lines-pick-1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=new-lines-picker-opt-1111]").trigger("click");
    await wrapper.get("[data-testid=new-lines-credit-1]").setValue("12000");
    await wrapper.get("[data-testid=new-summary]").setValue("年底提列折舊");
    await wrapper.get("[data-testid=new-draft]").trigger("click");
    await settle();
    // 決算調整期的傳票日期固定是年度最後一天（後端給），不是今天
    expect(bodyOf(callsTo(fetchMock, `${API}/vouchers`)[0])).toMatchObject({ period: "202513", voucher_date: "2025-12-31", summary: "年底提列折舊" });
  });

  it("simple mode with an adjustment period sends the fixed year-end date", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/voucher-periods`]: { items: [{ value: "", label: "跟傳票日期同一個月" }, { value: "202513", label: "2025 年決算調整期", voucher_date: "2025-12-31" }] },
        [`POST ${API}/vouchers`]: { result: "v9" },
        [`POST ${API}/vouchers/v9/post`]: { result: "v9" },
        [`${API}/vouchers/v9`]: voucher({ id: "v9", kind: "manual", source_link: null }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers/new?period=202513");
    await settle();
    expect(wrapper.find("[data-testid=simple-date]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=simple-fixed-date]").text()).toContain("2025-12-31");
    await wrapper.get("[data-testid=simple-source-kind-bank]").trigger("change");
    await wrapper.get("[data-testid=simple-source-bank]").setValue("b1");
    await wrapper.get("[data-testid=simple-use-opt-6112]").trigger("click");
    await wrapper.get("[data-testid=simple-amount]").setValue("21,000");
    await wrapper.get("[data-testid=simple-summary]").setValue("年底補記房租");
    await wrapper.get("[data-testid=simple-post]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/vouchers`)[0])).toMatchObject({ period: "202513", voucher_date: "2025-12-31" });
  });

  it("unknown ?period= is ignored and a yyyy13 draft keeps its period", async () => {
    const OPTIONS = [
      { value: "", label: "跟傳票日期同一個月（後端）" },
      { value: "202513", label: "2025 年決算調整期（後端）", voucher_date: "2025-12-31" },
    ];
    const draft = voucher({
      id: "v7",
      doc_no: null,
      status: "draft",
      voucher_date: "2025-12-31",
      period: "202513",
      row_version: 4,
      next_action: { verb: "post", label: "過帳" },
      secondary_actions: [{ verb: "update", label: "修改傳票草稿" }],
    });
    const fetchMock = stubApi(
      books({
        [`${API}/voucher-periods`]: { items: OPTIONS },
        [`${API}/vouchers/v7`]: draft,
        [`PATCH ${API}/vouchers/v7`]: { result: "v7" },
        [`POST ${API}/vouchers`]: { result: "v9" },
        [`${API}/vouchers/v9`]: voucher({ id: "v9", status: "draft" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v7");
    await settle();
    expect((wrapper.get("[data-testid=draft-period]").element as HTMLSelectElement).value).toBe("202513");
    expect(wrapper.find("[data-testid=draft-date]").exists()).toBe(false);
    await wrapper.get("[data-testid=draft-save]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/vouchers/v7`, "PATCH")[0])).toMatchObject({ period: "202513", voucher_date: "2025-12-31" });
    wrapper.unmount();
    document.body.innerHTML = "";

    const second = await mountApp("/erp/accounting/vouchers/new?period=209913");
    await settle();
    expect((second.wrapper.get("[data-testid=new-period]").element as HTMLSelectElement).value).toBe("");
  });

  it("voucher list ignores an unknown ?period= and a locked draft period shows no raw code", async () => {
    const PERIODS = [{ value: "202611", label: "2026 年 11 月（後端）" }];
    const fetchMock = stubApi(
      books({
        [`${API}/vouchers?period=209913&status=draft&limit=50`]: { items: [], next_cursor: null, periods: PERIODS },
        [`${API}/vouchers?status=draft&limit=50`]: { items: [voucher()], next_cursor: null, periods: PERIODS },
        [`${API}/voucher-periods`]: { items: [{ value: "", label: "跟傳票日期同一個月（後端）" }] },
        [`${API}/vouchers/v7`]: voucher({ id: "v7", doc_no: null, status: "draft", voucher_date: "2024-12-31", period: "202413", secondary_actions: [{ verb: "update", label: "修改傳票草稿" }] }),
      }),
    );
    let { wrapper, router } = await mountApp("/erp/accounting/vouchers?period=209913&status=draft");
    // 不在後端選項裡：改查全部，選單停在「全部」，也不出現 209913
    expect(callsTo(fetchMock, `${API}/vouchers?status=draft&limit=50`, "GET")).toHaveLength(1);
    // 網址也拿掉 period（其他篩選留著），只再查一次
    expect(router.currentRoute.value.path).toBe("/erp/accounting/vouchers");
    expect(router.currentRoute.value.query).toEqual({ status: "draft" });
    const select = wrapper.get("[data-testid=voucher-filter-period]");
    expect((select.element as HTMLSelectElement).value).toBe("");
    expect(select.findAll("option").map((o) => o.text())).toEqual(["全部", "2026 年 11 月（後端）"]);
    expect(wrapper.find("[data-testid=voucher-row-v1]").exists()).toBe(true);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 已鎖定的決算調整期草稿：保留原本的期別，但選單顯示中性的說明
    ({ wrapper } = await mountApp("/erp/accounting/vouchers/v7"));
    await settle();
    const draft = wrapper.get("[data-testid=draft-period]");
    expect((draft.element as HTMLSelectElement).value).toBe("202413");
    expect(draft.text()).not.toContain("202413");
    expect(draft.text()).toContain("這張草稿原本的期別");
  });

  it("leaving the voucher list before it loads keeps the next page's ?period=", async () => {
    const PERIODS = [{ value: "202611", label: "2026 年 11 月（後端）" }];
    let release = () => {};
    const gate = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      books({
        [`${API}/vouchers?period=209913&limit=50`]: async () => {
          await gate;
          return json(200, { items: [], next_cursor: null, periods: PERIODS });
        },
        [`${API}/vouchers?limit=50`]: { items: [voucher()], next_cursor: null, periods: PERIODS },
        [`${API}/voucher-periods`]: { items: [{ value: "", label: "跟傳票日期同一個月（後端）" }] },
      }),
    );
    const { router } = await mountApp("/erp/accounting/vouchers?period=209913");
    // 清單的回應還沒回來就換到新增傳票（它也用 ?period=）
    await router.push("/erp/accounting/vouchers/new?period=209913");
    await settle();
    release();
    await settle();
    expect(router.currentRoute.value.path).toBe("/erp/accounting/vouchers/new");
    expect(router.currentRoute.value.query).toEqual({ period: "209913" });
  });

  it("opening voucher reverse has a fixed date and no date input", async () => {
    const fetchMock = stubApi(
      books({
        [`${API}/vouchers/v1`]: voucher({ secondary_actions: [{ verb: "reverse", label: "沖回", hint: "只能在開帳日沖回（後端）", fixed_date: "2026-11-01" }] }),
        [`POST ${API}/vouchers/v1/reverse`]: { result: "v2" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v1");
    await wrapper.get("[data-testid=voucher-action-reverse]").trigger("click");
    expect(wrapper.find("[data-testid=voucher-reason-date]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=voucher-reason-fixed-date]").text()).toContain("2026-11-01");
    await wrapper.get("[data-testid=voucher-reason-input]").setValue("開帳日選錯");
    await wrapper.get("[data-testid=voucher-reason-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/vouchers/v1/reverse`)[0])).toEqual({ reason: "開帳日選錯" });
  });

  it("voucher list loads more and hides create without backend action", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/vouchers?limit=50`]: { items: [voucher()], next_cursor: "c2" },
        [`${API}/vouchers?cursor=c2&limit=50`]: { items: [voucher({ id: "v2", doc_no: "JV-202611-0002" })], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/vouchers");
    expect(wrapper.find("[data-testid=voucher-create]").exists()).toBe(false);
    await wrapper.get("[data-testid=voucher-more]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/vouchers?cursor=c2&limit=50`, "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=voucher-row-v1]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=voucher-row-v2]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=voucher-more]").exists()).toBe(false);
  });

  it("manually completed draft lets user add the missing party and saves with row version", async () => {
    const draft = voucher({
      id: "v7",
      doc_no: null,
      status: "draft",
      status_label: "草稿（後端）",
      lines: [
        { seq: 1, account: { id: "a-1191", code: "1191", name: "應收帳款", explanation: null }, debit: 10500, credit: 0, party: null, memo: null, invoice_no: null, due_date: null },
        { seq: 2, account: { id: "a-4111", code: "4111", name: "銷貨收入", explanation: null }, debit: 0, credit: 10500, party: null, memo: null, invoice_no: null, due_date: null },
      ],
      row_version: 4,
      next_action: { verb: "post", label: "過帳" },
      secondary_actions: [
        { verb: "update", label: "修改傳票草稿" },
        { verb: "void", label: "作廢" },
      ],
    });
    const fetchMock = stubApi(books({ [`${API}/vouchers/v7`]: draft, [`PATCH ${API}/vouchers/v7`]: { result: "v7" } }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v7");
    // 應收帳款依科目表要選往來對象，即使這一列目前沒有
    expect(wrapper.find("[data-testid=draft-lines-party-0]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=draft-lines-party-1]").exists()).toBe(false);
    // update 不是按鈕，是可以修改的表示
    expect(wrapper.find("[data-testid=voucher-action-update]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=voucher-action-post]").exists()).toBe(true);
    await wrapper.get("[data-testid=draft-summary]").setValue("補上客戶");
    await wrapper.get("[data-testid=draft-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, `${API}/vouchers/v7`, "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("4");
    expect(bodyOf(patch)).toMatchObject({ summary: "補上客戶", lines: [{ account_id: "a-1191", debit: 10500, credit: 0 }, { account_id: "a-4111", debit: 0, credit: 10500 }] });
  });

  it("draft without update action is read-only", async () => {
    stubApi(base("owner", { [`${API}/vouchers/v7`]: voucher({ id: "v7", status: "draft", secondary_actions: [] }) }));
    const { wrapper } = await mountApp("/erp/accounting/vouchers/v7");
    expect(wrapper.find("[data-testid=voucher-draft-edit]").exists()).toBe(false);
  });

  it("reverse and void ask for a reason with the backend hint", async () => {
    const hint = "不填日期就和原傳票同一天（後端說明）";
    const fetchMock = stubApi(
      books({
        [`${API}/vouchers/v1`]: voucher({ secondary_actions: [{ verb: "reverse", label: "沖回", hint }] }),
        [`POST ${API}/vouchers/v1/reverse`]: { result: "v2" },
        [`${API}/vouchers/v8`]: voucher({ id: "v8", status: "draft", secondary_actions: [{ verb: "void", label: "作廢" }] }),
        [`POST ${API}/vouchers/v8/void`]: { result: "v8" },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/vouchers/v1");
    await wrapper.get("[data-testid=voucher-action-reverse]").trigger("click");
    expect(wrapper.get("[data-testid=voucher-reason-hint]").text()).toBe(hint);
    await wrapper.get("[data-testid=voucher-reason-submit]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/vouchers/v1/reverse`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=voucher-reason-error]").text()).toContain("請填寫原因");
    await wrapper.get("[data-testid=voucher-reason-input]").setValue("重複入帳");
    await wrapper.get("[data-testid=voucher-reason-date]").setValue("2026-12-01");
    await wrapper.get("[data-testid=voucher-reason-submit]").trigger("click");
    await settle();
    const [rev] = callsTo(fetchMock, `${API}/vouchers/v1/reverse`);
    expect(bodyOf(rev)).toEqual({ reason: "重複入帳", voucher_date: "2026-12-01" });
    expect(header(rev, "If-Match-Record")).toBe("2");

    await router.push("/erp/accounting/vouchers/v8");
    await settle();
    await wrapper.get("[data-testid=voucher-action-void]").trigger("click");
    expect(wrapper.find("[data-testid=voucher-reason-date]").exists()).toBe(false);
    await wrapper.get("[data-testid=voucher-reason-input]").setValue("開錯了");
    await wrapper.get("[data-testid=voucher-reason-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/vouchers/v8/void`)[0])).toEqual({ reason: "開錯了" });
  });

  it("posting pending shows the backend error on the row", async () => {
    const message = "這筆事件已經不是失敗狀態（後端訊息）";
    stubApi(
      books({
        [`${API}/posting/pending`]: {
          items: [
            { event_id: 103, seq: 1, event_type: "purchasing.receipt_posted", doc_kind: "pur_receipt", doc_id: "p1", doc_no: "PR-1", occurred_on: "2026-11-02", code: "account_role_missing", message: "少了科目", attempts: 1, age_days: 2, actions: [{ verb: "retry", label: "重新入帳" }] },
          ],
        },
        [`POST ${API}/posting/retry`]: err(409, "posting_not_failed", message),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/posting-pending");
    await wrapper.get("[data-testid=pending-103-retry]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=pending-103-error-message]").text()).toBe(message);
  });

  it("posting pending shows the backfill notice and retries it", async () => {
    let dead = true;
    const fetchMock = stubApi(
      books({
        [`${API}/posting/pending`]: () =>
          json(200, {
            items: [],
            notices: dead ? [{ code: "backfill_dead", message: "補傳票沒有完成（後端訊息）", actions: [{ verb: "backfill_retry", label: "重新補傳票（後端）" }] }] : [],
          }),
        [`POST ${API}/posting/backfill-retry`]: () => {
          dead = false;
          return json(200, { result: "c1", version: 2 });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/posting-pending");
    await settle();
    const box = wrapper.get("[data-testid=pending-notice-backfill_dead]");
    expect(box.text()).toContain("補傳票沒有完成（後端訊息）");
    // 有補傳票的提醒時，不說「所有單據都已經入帳」
    expect(wrapper.find("[data-testid=pending-empty]").exists()).toBe(false);
    const button = wrapper.get("[data-testid=pending-notice-backfill_retry]");
    expect(button.text()).toBe("重新補傳票（後端）");
    await button.trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/posting/backfill-retry`)).toHaveLength(1);
    expect(wrapper.find("[data-testid=pending-notice-backfill_dead]").exists()).toBe(false);
    // 提醒消失、也沒有待處理的項目：才說都已經入帳
    expect(wrapper.find("[data-testid=pending-empty]").exists()).toBe(true);
  });
});
