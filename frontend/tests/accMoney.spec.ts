import type { VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, type Mock, vi } from "vitest";
import { bookkeepingWordsIn } from "../src/modules/accounting/production/components/plainWords";
import { invalidateChart } from "../src/modules/accounting/production/components/useChart";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi, waitFor } from "./authHarness";
import { docOut } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, customer, roleView } from "./prodHarness";
import "../src/modules/accounting/production/money/ReceiptsPage.vue";
import "../src/modules/accounting/production/money/ReceiptPage.vue";
import "../src/modules/accounting/production/money/PaymentPage.vue";
import "../src/modules/accounting/production/money/ExpensePage.vue";
import "../src/modules/accounting/production/money/ExpensesPage.vue";
import "../src/modules/accounting/production/money/BalancesPage.vue";
import "../src/modules/accounting/production/money/ChecksPage.vue";

beforeEach(() => {
  resetClient();
  invalidateChart();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";

const OPTIONS = {
  item_types: [],
  money_methods: [
    { value: "bank", label: "匯款" },
    { value: "cash", label: "現金" },
    { value: "check", label: "支票" },
  ],
  deduction_codes: [
    { value: "1", label: "可以扣抵（後端）" },
    { value: "3", label: "不能扣抵（後端）" },
  ],
  invoice_formats: [
    { value: "e_invoice", label: "電子發票（後端）" },
    { value: "triplicate", label: "三聯式手開發票（後端）" },
  ],
  check_statuses: [
    { value: "holding", label: "還沒兌現（後端）" },
    { value: "cleared", label: "已兌現（後端）" },
  ],
};

const BANKS = {
  items: [{ id: "b1", bank_code: "012", branch_code: null, account_no: "123456789012", display_name: "台北富邦活存", account_id: "a-1113-01", account_code: "1113-01", opening_date: null, archived_at: null, row_version: 1 }],
};

const OPEN_ITEMS = {
  items: [
    { id: "oi1", doc_kind: "sal_shipment", doc_id: "s1", doc_no: "SO-202611-0001", doc_date: "2026-11-01", due_date: "2026-11-01", amount: 10500, open_amount: 10500, overdue: true },
    { id: "oi2", doc_kind: "sal_shipment", doc_id: "s2", doc_no: "SO-202611-0002", doc_date: "2026-11-10", due_date: "2026-12-10", amount: 5000, open_amount: 5000, overdue: false },
  ],
};

const OPEN_URL = `${API}/open-items?side=receivable&party_kind=customer&party_id=c1&status=open`;
const suggestUrl = (amount: number, fee = 0, allocated?: number, method?: string) =>
  `${API}/open-items/suggest?side=receivable&party_kind=customer&party_id=c1&amount=${amount}&fee=${fee}${allocated === undefined ? "" : `&allocated=${allocated}`}${method === undefined ? "" : `&method=${method}`}`;
const BOTH = [{ open_item_id: "oi1", amount: 10500 }, { open_item_id: "oi2", amount: 5000 }];
const suggestion = (items: { open_item_id: string; amount: number }[], usable: number, excess_label: string | null) => ({ items, usable, excess_label });
/** 前端不得自己組多收／多付的說明（規則在後端）。 */
const FRONTEND_EXCESS = /下次(出貨|進貨)時可以抵/;
/** 等手動勾選後的說明更新：防抖之後才問後端，等到這個網址多了一次請求（不靠固定的等待時間）。 */
async function afterLabelDebounce(fetchMock: Mock, url: string): Promise<void> {
  const before = callsTo(fetchMock, url, "GET").length;
  await waitFor(() => callsTo(fetchMock, url, "GET").length > before);
}

const CATEGORIES = [
  { account_id: "a-6112", label: "租金支出", explanation: "店面、倉庫的房租", recent: false, hint: null },
  { account_id: "a-5151", label: "間接人工（製造費用）", explanation: "工廠裡不是直接做產品的人的薪水", recent: true, hint: "這筆會在月底分攤到工單成本" },
  { account_id: "a-6116", label: "水電瓦斯費", explanation: "電費、水費、瓦斯費", recent: false, hint: null },
];

const COLUMNS = [
  { key: "current", label: "還沒到期（後端）", overdue: false },
  { key: "d1_30", label: "逾期 1–30 天（後端）", overdue: true },
  { key: "d31_60", label: "逾期 31–60 天（後端）", overdue: true },
  { key: "d61_90", label: "逾期 61–90 天（後端）", overdue: true },
  { key: "d90_plus", label: "逾期超過 90 天（後端）", overdue: true },
];
const VIEWS_URL = `${API}/balances/views`;
const BOTH_VIEWS = [
  { key: "ar", label: "客戶欠我們" },
  { key: "ap", label: "我們欠供應商" },
];

function aging(over: Record<string, unknown> = {}) {
  return {
    columns: COLUMNS,
    rows: [
      { party_kind: "customer", party_id: "c1", name: "好客商行", current: 5000, d1_30: 3000, d31_60: 0, d61_90: 0, d90_plus: 2000, total: 10000 },
      { party_kind: "customer", party_id: "c2", name: "大同茶行", current: 13000, d1_30: 0, d31_60: 0, d61_90: 0, d90_plus: 0, total: 13000 },
    ],
    totals: { current: 18000, d1_30: 3000, d31_60: 0, d61_90: 0, d90_plus: 2000, total: 23000 },
    create_actions: [{ verb: "create", label: "新增收款", to: "/erp/money/receipts/new" }],
    ...over,
  };
}

const STATEMENT = {
  opening: 0,
  rows: [
    { date: "2026-11-01", doc_no: "SO-202611-0001", kind: "出貨", amount: 10500, balance: 10500 },
    { date: "2026-11-05", doc_no: "RC-202611-0001", kind: "收款", amount: -500, balance: 10000 },
  ],
  closing: 10000,
};

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": OPTIONS,
    [`${API}/bank-accounts`]: BANKS,
    "/api/v1/crm/customers?limit=20": { items: [{ id: "c1", name: "好客商行" }], next_cursor: null },
    "/api/v1/purchasing/suppliers?limit=20": { items: [{ id: "s9", name: "大同茶行" }], next_cursor: null },
    [OPEN_URL]: OPEN_ITEMS,
    [`${API}/expense-categories`]: CATEGORIES,
    [VIEWS_URL]: BOTH_VIEWS,
    ...over,
  };
}

const err = (status: number, code: string, message: string) => () => json(status, { error: { code, message } });

/** 今天（臺北）在測試中固定，帳齡的 `as_of` 才能比對。 */
function today(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
}
const agingUrl = (side: "ar" | "ap") => `${API}/${side}/aging?as_of=${today()}&group=party`;

async function pickCustomer(wrapper: VueWrapper, testid = "receipt"): Promise<void> {
  await wrapper.get(`[data-testid=${testid}-party-select]`).setValue("c1");
  await settle();
}

function receiptDoc(over: Record<string, unknown> = {}) {
  return docOut("acc_receipt", "r1", {
    doc_no: "RC-202611-0001",
    status_label: "草稿（後端）",
    party_kind: "customer",
    party_id: "c1",
    party_name: "好客商行",
    method: "bank",
    method_label: "匯款",
    bank_account_id: "b1",
    bank_account_name: "台北富邦活存",
    check_no: null,
    check_due_date: null,
    amount: 17500,
    fee: 0,
    allocations: [
      { open_item_id: "oi1", amount: 10500, doc_no: "SO-202611-0001", doc_kind: "sal_shipment", doc_id: "s1" },
      { open_item_id: "oi2", amount: 5000, doc_no: "SO-202611-0002", doc_kind: "sal_shipment", doc_id: "s2" },
    ],
    excess_label: "多收的 2,000 元記為預收（後端）",
    next_action: { verb: "post", label: "確認收款" },
    secondary_actions: [],
    ...over,
  });
}

describe("money pages", () => {
  it("money pages never show bookkeeping words", async () => {
    stubApi(
      base("owner", {
        [suggestUrl(17500)]: suggestion(BOTH, 17500, "多收的 2,000 元會記為預收（後端）"),
        [`${API}/open-items?side=payable&party_kind=supplier&party_id=s9&status=open`]: { items: [] },
        [agingUrl("ar")]: aging(),
        [agingUrl("ap")]: aging({ rows: [{ party_kind: "supplier", party_id: "s9", name: "大同茶行", current: 0, d1_30: 15750, d31_60: 0, d61_90: 0, d90_plus: 0, total: 15750 }], totals: { current: 0, d1_30: 15750, d31_60: 0, d61_90: 0, d90_plus: 0, total: 15750 } }),
        [`${API}/ar/statement?party_kind=customer&party_id=c1`]: STATEMENT,
        [`${API}/receipts/r1`]: receiptDoc(),
      }),
    );
    const words = (w: VueWrapper, sel: string) => bookkeepingWordsIn(w.get(sel).text());

    // 收款（表單全部展開：選客戶、填金額、選支票）
    let { wrapper } = await mountApp("/erp/money/receipts/new");
    await pickCustomer(wrapper);
    await wrapper.get("[data-testid=receipt-amount]").setValue("17500");
    await wrapper.get("[data-testid=receipt-amount]").trigger("change");
    await settle();
    await wrapper.get("[data-testid=receipt-method-check]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=receipt-check-no]").exists()).toBe(true);
    expect(words(wrapper, "[data-testid=page-receipt]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 收款單檢視
    ({ wrapper } = await mountApp("/erp/money/receipts/r1"));
    expect(wrapper.get("[data-testid=receipt-summary]").text()).toContain("好客商行");
    expect(words(wrapper, "[data-testid=page-receipt]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 付款
    ({ wrapper } = await mountApp("/erp/money/payments/new"));
    await wrapper.get("[data-testid=payment-party-select]").setValue("s9");
    await settle();
    await wrapper.get("[data-testid=payment-method-bank]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=payment-bank]").exists()).toBe(true);
    expect(words(wrapper, "[data-testid=page-payment]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 費用（有統一發票、還沒付）
    ({ wrapper } = await mountApp("/erp/money/expenses/new"));
    await wrapper.get("[data-testid=expense-has-invoice]").setValue(true);
    await wrapper.get("[data-testid=expense-paid-no]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=expense-invoice-format]").exists()).toBe(true);
    expect(words(wrapper, "[data-testid=page-expense]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 欠款（兩個頁籤加對帳單）
    ({ wrapper } = await mountApp("/erp/money/balances"));
    await wrapper.get("[data-testid=balances-statement-c1]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=statement-c1]").text()).toContain("RC-202611-0001");
    expect(words(wrapper, "[data-testid=page-balances]")).toEqual([]);
    await wrapper.get("[data-testid=balances-tab-ap]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=balances-table]").text()).toContain("大同茶行");
    expect(words(wrapper, "[data-testid=page-balances]")).toEqual([]);
  });

  it("receipt auto allocates oldest and explains overpay", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [suggestUrl(15500)]: suggestion(BOTH, 15500, null),
        [suggestUrl(17500)]: suggestion(BOTH, 17500, "多收的 2,000 元會記為預收（後端）"),
        [suggestUrl(17500, 0, 10500)]: suggestion(BOTH, 17500, "多收的 7,000 元會記為預收（後端）"),
        [suggestUrl(17500, 0, 15500)]: suggestion(BOTH, 17500, "多收的 2,000 元會記為預收（後端）"),
        [`POST ${API}/receipts`]: { result: "r1" },
        [`${API}/receipts/r1`]: receiptDoc(),
        [`POST ${API}/receipts/r1/post`]: { result: "r1" },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/money/receipts/new");
    await pickCustomer(wrapper);
    // 選了客戶就列出還沒收的單據；逾期的醒目顯示
    expect(wrapper.get("[data-testid=alloc-open-oi1]").classes()).toContain("money-overdue");
    expect(wrapper.get("[data-testid=alloc-open-oi2]").classes()).not.toContain("money-overdue");

    // 金額剛好等於兩筆合計：自動勾選，沒有多收
    await wrapper.get("[data-testid=receipt-amount]").setValue("15,500");
    await wrapper.get("[data-testid=receipt-amount]").trigger("change");
    await settle();
    expect((wrapper.get("[data-testid=alloc-check-oi1]").element as HTMLInputElement).checked).toBe(true);
    expect((wrapper.get("[data-testid=alloc-check-oi2]").element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.find("[data-testid=receipt-excess-note]").exists()).toBe(false);

    // 金額比合計多 2,000
    await wrapper.get("[data-testid=receipt-amount]").setValue("17500");
    await wrapper.get("[data-testid=receipt-amount]").trigger("change");
    await settle();
    // 說明照登後端的 excess_label，前端不自己組句
    expect(wrapper.get("[data-testid=receipt-excess-note]").text()).toBe("多收的 2,000 元會記為預收（後端）");
    expect(wrapper.get("[data-testid=page-receipt]").text()).not.toMatch(FRONTEND_EXCESS);
    expect(wrapper.get("[data-testid=alloc-total]").text()).toContain("15,500");

    // 取消勾選第二筆：帶目前勾選合計再問後端，說明跟著換，勾選不被建議蓋掉
    await wrapper.get("[data-testid=alloc-check-oi2]").setValue(false);
    await afterLabelDebounce(fetchMock, suggestUrl(17500, 0, 10500));
    expect(callsTo(fetchMock, suggestUrl(17500, 0, 10500), "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=receipt-excess-note]").text()).toBe("多收的 7,000 元會記為預收（後端）");
    expect((wrapper.get("[data-testid=alloc-check-oi2]").element as HTMLInputElement).checked).toBe(false);
    // 再勾回來
    await wrapper.get("[data-testid=alloc-check-oi2]").setValue(true);
    await afterLabelDebounce(fetchMock, suggestUrl(17500, 0, 15500));
    expect(wrapper.get("[data-testid=receipt-excess-note]").text()).toBe("多收的 2,000 元會記為預收（後端）");

    await wrapper.get("[data-testid=receipt-method-bank]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=receipt-bank]").setValue("b1");
    await wrapper.get("[data-testid=receipt-form]").trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, `${API}/receipts`);
    const body = bodyOf(post);
    expect(body.allocations).toEqual([
      { open_item_id: "oi1", amount: 10500 },
      { open_item_id: "oi2", amount: 5000 },
    ]);
    expect(body).toMatchObject({ party_kind: "customer", party_id: "c1", method: "bank", bank_account_id: "b1", amount: 17500, fee: 0 });
    expect(body).not.toHaveProperty("check_no");

    // 存好後前往收款單；「確認收款」照後端的 next_action，帶 If-Match-Record
    expect(router.currentRoute.value.fullPath).toBe("/erp/money/receipts/r1");
    expect(wrapper.get("[data-testid=receipt-excess]").text()).toBe("多收的 2,000 元記為預收（後端）");
    const primary = wrapper.get("[data-testid=doc-primary]");
    expect(primary.text()).toBe("確認收款");
    await primary.trigger("click");
    await settle();
    const [verb] = callsTo(fetchMock, `${API}/receipts/r1/post`);
    expect(header(verb, "If-Match-Record")).toBe("3");
  });

  it("receipt shows backend errors and void needs reason", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/receipts/r1`]: receiptDoc({ status: "posted", status_label: "已確認（後端）", next_action: null, void: { allowed: true, reason: null, alternative: null } }),
        [`POST ${API}/receipts/r1/void`]: err(409, "period_locked", "11 月已經結帳，不能作廢這張收款單。請先到月結重新開啟 11 月。"),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/receipts/r1");
    expect(wrapper.find("[data-testid=doc-primary]").exists()).toBe(false);
    // 不能修改（後端沒有給 update）
    expect(wrapper.find("[data-testid=receipt-form]").exists()).toBe(false);
    await wrapper.get("[data-testid=doc-void]").trigger("click");
    await wrapper.get("[data-testid=void-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/receipts/r1/void`)).toHaveLength(0);
    await wrapper.get("[data-testid=void-reason]").setValue("客戶匯錯帳號");
    await wrapper.get("[data-testid=void-confirm]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `${API}/receipts/r1/void`);
    expect(bodyOf(call)).toEqual({ reason: "客戶匯錯帳號" });
    expect(wrapper.get("[data-testid=receipt-error-message]").text()).toBe("11 月已經結帳，不能作廢這張收款單。請先到月結重新開啟 11 月。");
    // 後端拒絕：作廢表單與原因都留著，可以直接再送
    expect((wrapper.get("[data-testid=void-reason]").element as HTMLInputElement).value).toBe("客戶匯錯帳號");
  });

  it("receipt check fields only for check", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [suggestUrl(15500)]: suggestion(BOTH, 15500, null),
        [`POST ${API}/receipts`]: { result: "r1" },
        [`${API}/receipts/r1`]: receiptDoc({ method: "check", method_label: "支票", check_no: "AB0001234", check_due_date: "2026-12-31", bank_account_id: null, bank_account_name: null }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/receipts/new");
    // 方式只有後端給的三種
    expect(wrapper.get("[data-testid=receipt-methods]").findAll("label").map((l) => l.text())).toEqual(["匯款", "現金", "支票"]);
    expect(wrapper.find("[data-testid=receipt-check-no]").exists()).toBe(false);
    await wrapper.get("[data-testid=receipt-method-cash]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=receipt-check-no]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=receipt-check-due]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=receipt-bank]").exists()).toBe(false);
    await wrapper.get("[data-testid=receipt-method-check]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=receipt-check-no]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=receipt-check-due]").exists()).toBe(true);

    await pickCustomer(wrapper);
    await wrapper.get("[data-testid=receipt-amount]").setValue("15500");
    await wrapper.get("[data-testid=receipt-amount]").trigger("change");
    await settle();
    // 票號沒填：不送出
    await wrapper.get("[data-testid=receipt-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/receipts`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=receipt-form-error-message]").text()).toContain("票號");
    await wrapper.get("[data-testid=receipt-check-no]").setValue("AB0001234");
    await wrapper.get("[data-testid=receipt-check-due]").setValue("2026-12-31");
    await wrapper.get("[data-testid=receipt-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(fetchMock, `${API}/receipts`)[0]);
    expect(body).toMatchObject({ method: "check", check_no: "AB0001234", check_due_date: "2026-12-31" });
    expect(body).not.toHaveProperty("bank_account_id");
    expect(wrapper.get("[data-testid=receipt-summary]").text()).toContain("票號 AB0001234");
  });

  it("payment to other party has no party and no overpay text", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/open-items?side=payable&party_kind=none&status=open`]: {
          items: [{ id: "op1", doc_kind: "acc_expense", doc_id: "e1", doc_no: "EX-202611-0001", doc_date: "2026-11-03", due_date: null, amount: 800, open_amount: 800, overdue: false }],
        },
        // 沒有對象：後端不給多付說明（null），畫面什麼都不寫
        [`${API}/open-items/suggest?side=payable&party_kind=none&amount=1000&fee=0`]: suggestion([{ open_item_id: "op1", amount: 800 }], 1000, null),
        [`POST ${API}/payments`]: { result: "p1" },
        [`${API}/payments/p1`]: docOut("acc_payment", "p1", { party_kind: null, party_id: null, party_name: null, method: "cash", method_label: "現金", bank_account_id: null, check_no: null, check_due_date: null, amount: 1000, fee: 0, allocations: [] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/payments/new");
    await wrapper.get("[data-testid=payment-party-kind-none]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=payment-party-select]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=alloc-row-op1]").exists()).toBe(true);
    await wrapper.get("[data-testid=payment-amount]").setValue("1000");
    await wrapper.get("[data-testid=payment-amount]").trigger("change");
    await settle();
    expect((wrapper.get("[data-testid=alloc-check-op1]").element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.find("[data-testid=payment-excess-note]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=page-payment]").text()).not.toMatch(FRONTEND_EXCESS);
    await wrapper.get("[data-testid=payment-method-cash]").setValue(true);
    await wrapper.get("[data-testid=payment-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/payments`)[0])).toMatchObject({ party_kind: null, party_id: null, method: "cash", amount: 1000, allocations: [{ open_item_id: "op1", amount: 800 }] });
    expect(wrapper.get("[data-testid=payment-summary]").text()).toContain("其他（沒有指定對象）");
  });

  it("receipt draft edit refills form and sends PATCH", async () => {
    const draft = receiptDoc({
      amount: 15450,
      fee: 50,
      notes: "11 月貨款",
      allocations: [{ open_item_id: "oi1", amount: 10500, doc_no: "SO-202611-0001", doc_kind: "sal_shipment", doc_id: "s1" }],
      excess_label: "多收的 5,000 元記為預收（後端）",
      secondary_actions: [{ verb: "update", label: "修改" }],
    });
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/receipts/r1`]: draft,
        [`PATCH ${API}/receipts/r1`]: { result: "r1" },
        [suggestUrl(16000, 50, undefined, "bank")]: suggestion(BOTH, 16050, "多收的 550 元會記為預收（後端）"),
        [suggestUrl(16000, 80, undefined, "bank")]: suggestion(BOTH, 16080, "多收的 580 元會記為預收（後端）"),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/money/receipts/r1");
    const val = (id: string) => (wrapper.get(`[data-testid=${id}]`).element as HTMLInputElement).value;
    // 回填：金額、匯費、方式、帳戶、勾選與後端的多收說明
    expect(val("receipt-amount")).toBe("15,450");
    expect(val("receipt-fee")).toBe("50");
    expect((wrapper.get("[data-testid=receipt-method-bank]").element as HTMLInputElement).checked).toBe(true);
    expect(val("receipt-bank")).toBe("b1");
    expect(val("receipt-notes")).toBe("11 月貨款");
    expect((wrapper.get("[data-testid=alloc-check-oi1]").element as HTMLInputElement).checked).toBe(true);
    expect(val("alloc-amount-oi1")).toBe("10,500");
    expect((wrapper.get("[data-testid=alloc-check-oi2]").element as HTMLInputElement).checked).toBe(false);
    expect(wrapper.get("[data-testid=receipt-excess-note]").text()).toBe("多收的 5,000 元記為預收（後端）");

    // 匯費大於 0：金額與匯費分開送給後端，由後端決定怎麼算
    await wrapper.get("[data-testid=receipt-amount]").setValue("16000");
    await wrapper.get("[data-testid=receipt-fee]").setValue("80");
    await settle();
    expect(callsTo(fetchMock, suggestUrl(16000, 80, undefined, "bank"), "GET")).toHaveLength(1);
    expect(fetchMock.mock.calls.some((c) => String(c[0]).includes("amount=16080"))).toBe(false);
    expect(wrapper.get("[data-testid=receipt-excess-note]").text()).toBe("多收的 580 元會記為預收（後端）");

    await wrapper.get("[data-testid=receipt-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, `${API}/receipts/r1`, "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("3");
    expect(bodyOf(patch)).toEqual({
      party_kind: "customer",
      party_id: "c1",
      doc_date: "2026-11-05",
      method: "bank",
      bank_account_id: "b1",
      amount: 16000,
      fee: 80,
      allocations: [
        { open_item_id: "oi1", amount: 10500 },
        { open_item_id: "oi2", amount: 5000 },
      ],
      notes: "11 月貨款",
    });
    expect(wrapper.text()).toContain("已儲存。");

    // 換到新增：表單是空的，不帶上一張的資料
    await router.push("/erp/money/receipts/new");
    await settle();
    expect(val("receipt-amount")).toBe("");
    expect(val("receipt-fee")).toBe("");
    expect(wrapper.find("[data-testid=alloc-list]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=receipt-excess-note]").exists()).toBe(false);
  });

  it("expense draft edit refills bank, invoice and supplier", async () => {
    const draft = (over: Record<string, unknown>) =>
      docOut("acc_expense", "e1", {
        account_id: "a-6112",
        category_label: "租金支出",
        description: "11 月房租",
        amount: 21000,
        evidence: "invoice",
        invoice_format: "e_invoice",
        invoice_format_label: "電子發票（後端）",
        invoice_no: "AB12345678",
        seller_tax_id: "12345675",
        invoice_date: "2026-10-30",
        deduction_code: "3",
        deduction_label: "不能扣抵（後端）",
        paid: "paid",
        pay_from: "bank",
        bank_account_id: "b1",
        supplier_id: null,
        supplier_name: null,
        payment_label: "從台北富邦活存付（後端）",
        hint: null,
        attachments: [{ id: "att1", file_name: "發票.jpg", mime: "image/jpeg" }],
        secondary_actions: [{ verb: "update", label: "修改" }],
        ...over,
      });
    let current = draft({});
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/expenses/e1`]: () => json(200, current),
        [`PATCH ${API}/expenses/e1`]: { result: "e1" },
        "/api/v1/purchasing/suppliers?limit=20": { items: [], next_cursor: null },
      }),
    );
    let { wrapper } = await mountApp("/erp/money/expenses/e1");
    const val = (id: string) => (wrapper.get(`[data-testid=${id}]`).element as HTMLInputElement).value;
    expect(val("expense-category")).toBe("a-6112");
    expect(val("expense-amount")).toBe("21,000");
    expect((wrapper.get("[data-testid=expense-has-invoice]").element as HTMLInputElement).checked).toBe(true);
    expect(val("expense-invoice-no")).toBe("AB12345678");
    expect(val("expense-seller-tax-id")).toBe("12345675");
    expect(val("expense-invoice-format")).toBe("e_invoice");
    // 發票日期帶入已存的值（T10 R1-m3）
    expect(val("expense-invoice-date")).toBe("2026-10-30");
    // 從銀行付的：下拉選中的是帳戶 id，不是 "bank"
    expect(val("expense-pay-from")).toBe("b1");
    // 能不能扣抵：選項與名稱都是後端給的，修改時帶入已存的值
    expect(val("expense-deduction")).toBe("3");
    expect(wrapper.get("[data-testid=expense-deduction]").findAll("option").map((o) => o.text())).toEqual(["可以扣抵（後端）", "不能扣抵（後端）"]);
    expect(wrapper.get("[data-testid=attachment-list]").text()).toContain("發票.jpg");
    await wrapper.get("[data-testid=expense-description]").setValue("11 月店面房租");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, `${API}/expenses/e1`, "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("3");
    expect(bodyOf(patch)).toEqual({
      doc_date: "2026-11-05",
      account_id: "a-6112",
      description: "11 月店面房租",
      amount: 21000,
      evidence: "invoice",
      paid: "paid",
      attachment_ids: ["att1"],
      invoice_no: "AB12345678",
      seller_tax_id: "12345675",
      invoice_format: "e_invoice",
      invoice_date: "2026-10-30",
      deduction_code: "3",
      pay_from: "bank",
      bank_account_id: "b1",
    });
    wrapper.unmount();
    document.body.innerHTML = "";

    // 還沒付、付給供應商：顯示已存的供應商名稱，送出帶 supplier_id
    resetClient();
    current = draft({ evidence: "receipt", invoice_format: null, invoice_no: null, seller_tax_id: null, paid: "unpaid", pay_from: null, bank_account_id: null, supplier_id: "s9", supplier_name: "大同茶行", attachments: [] });
    const mock2 = stubApi(
      base("owner", {
        [`${API}/expenses/e1`]: () => json(200, current),
        [`PATCH ${API}/expenses/e1`]: { result: "e1" },
        "/api/v1/purchasing/suppliers?limit=20": { items: [], next_cursor: null },
      }),
    );
    ({ wrapper } = await mountApp("/erp/money/expenses/e1"));
    expect((wrapper.get("[data-testid=expense-paid-no]").element as HTMLInputElement).checked).toBe(true);
    const sup = wrapper.get("[data-testid=expense-supplier-select]");
    expect((sup.element as HTMLSelectElement).value).toBe("s9");
    expect(sup.text()).toContain("大同茶行");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(mock2, `${API}/expenses/e1`, "PATCH")[0]);
    expect(body).toMatchObject({ paid: "unpaid", supplier_id: "s9", evidence: "receipt" });
    expect(body).not.toHaveProperty("pay_from");
    expect(body).not.toHaveProperty("invoice_no");
  });

  it("bank list failure is explained", async () => {
    stubApi(base("warehouse", { [`${API}/bank-accounts`]: err(403, "permission_denied", "沒有權限") }));
    const { wrapper } = await mountApp("/erp/money/expenses/new");
    expect(wrapper.get("[data-testid=expense-banks-failed]").text()).toContain("讀不到銀行帳戶清單");
  });

  it("balances without any view explains instead of a blank page", async () => {
    const fetchMock = stubApi(base("owner", { [VIEWS_URL]: [] }));
    const { wrapper } = await mountApp("/erp/money/balances");
    expect(wrapper.get("[data-testid=balances-no-views]").text()).toBe("目前沒有可以看的欠款。");
    expect(wrapper.findAll("[role=tab]")).toHaveLength(0);
    expect(callsTo(fetchMock, agingUrl("ar"), "GET")).toHaveLength(0);
  });

  it("balances shows exactly the tabs the backend returns", async () => {
    const fetchMock = stubApi(base("owner", { [VIEWS_URL]: [{ key: "ap", label: "我們欠供應商（後端）" }], [agingUrl("ap")]: aging({ create_actions: [] }), [agingUrl("ar")]: aging() }));
    const { wrapper } = await mountApp("/erp/money/balances");
    expect(wrapper.get("[data-testid=balances-tabs]").findAll("[role=tab]").map((t) => t.text())).toEqual(["我們欠供應商（後端）"]);
    expect(callsTo(fetchMock, agingUrl("ap"), "GET")).toHaveLength(1);
    expect(callsTo(fetchMock, agingUrl("ar"), "GET")).toHaveLength(0);
  });

  it("sales order header shows customer balance", async () => {
    const BAL = `${API}/party-balance?party_kind=customer&party_id=c1`;
    const order = { "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { customer_id: "c1", status: "confirmed" }), [BAL]: { receivable: 23000, payable: 0, advance: 0, prepaid: 0, overdue: 5000 } };
    const fetchMock = stubApi(base("owner", order));
    let { wrapper } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.get("[data-testid=party-balance]").text()).toBe("目前未收 23,000 元，其中逾期 5,000 元");
    wrapper.unmount();
    document.body.innerHTML = "";

    // 公司沒有啟用會計：不呼叫、不顯示
    resetClient();
    const noAcc = stubApi({ ...base("owner", order), "/api/v1/workspace/view": roleView("owner", C1, "csrf-view", ["crm", "inventory", "purchasing", "sales"]) });
    ({ wrapper } = await mountApp("/erp/sales/orders/o1"));
    expect(wrapper.find("[data-testid=doc-sal_order]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=party-balance]").exists()).toBe(false);
    expect(callsTo(noAcc, BAL, "GET")).toHaveLength(0);
    expect(callsTo(fetchMock, BAL, "GET")).toHaveLength(1);
  });

  it("expense invoice fields and mfg hint", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`POST ${API}/expenses`]: { result: "e1" },
        [`${API}/expenses/e1`]: docOut("acc_expense", "e1", {
          account_id: "a-5151",
          category_label: "間接人工（製造費用）",
          description: "臨時工",
          amount: 1200,
          evidence: "receipt",
          invoice_format: null,
          invoice_no: null,
          seller_tax_id: null,
          paid: "paid",
          pay_from: "cash",
          bank_account_id: null,
          supplier_id: null,
          payment_label: "已用現金付（後端）",
          hint: "這筆會在月底分攤到工單成本",
          attachments: [],
          next_action: { verb: "post", label: "確認費用" },
          secondary_actions: [],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/expenses/new");
    const options = wrapper.get("[data-testid=expense-category]").findAll("option");
    // 第一項是「（請選擇）」，接著是最近用過的類別；選項顯示名稱與說明
    expect(options[1].attributes("value")).toBe("a-5151");
    expect(options[1].text()).toBe("間接人工（製造費用）：工廠裡不是直接做產品的人的薪水");
    expect(wrapper.find("[data-testid=expense-invoice-no]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=expense-seller-tax-id]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=expense-hint]").exists()).toBe(false);

    await wrapper.get("[data-testid=expense-category]").setValue("a-5151");
    await settle();
    expect(wrapper.get("[data-testid=expense-hint]").text()).toBe("這筆會在月底分攤到工單成本");
    await wrapper.get("[data-testid=expense-category]").setValue("a-6112");
    await settle();
    expect(wrapper.find("[data-testid=expense-hint]").exists()).toBe(false);
    await wrapper.get("[data-testid=expense-category]").setValue("a-5151");

    // 勾了「有統一發票」才出現發票欄位，發票種類是後端的白話選項
    await wrapper.get("[data-testid=expense-has-invoice]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=expense-invoice-no]").setValue("AB12345678");
    expect(wrapper.get("[data-testid=expense-invoice-format]").findAll("option").map((o) => o.text())).toEqual(["（請選擇）", "電子發票（後端）", "三聯式手開發票（後端）"]);
    // 又取消：已填的發票號碼不送出
    await wrapper.get("[data-testid=expense-has-invoice]").setValue(false);
    await settle();
    expect(wrapper.find("[data-testid=expense-invoice-no]").exists()).toBe(false);

    await wrapper.get("[data-testid=expense-description]").setValue("臨時工");
    await wrapper.get("[data-testid=expense-amount]").setValue("1,200");
    await wrapper.get("[data-testid=expense-pay-from]").setValue("cash");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(fetchMock, `${API}/expenses`)[0]);
    expect(body).toMatchObject({ account_id: "a-5151", description: "臨時工", amount: 1200, evidence: "receipt", paid: "paid", pay_from: "cash", attachment_ids: [] });
    expect(body).not.toHaveProperty("invoice_no");
    expect(body).not.toHaveProperty("seller_tax_id");
    expect(body).not.toHaveProperty("invoice_format");
    expect(body).not.toHaveProperty("deduction_code");
    // 單據頁照登後端的 hint
    expect(wrapper.get("[data-testid=expense-doc-hint]").text()).toBe("這筆會在月底分攤到工單成本");
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("確認費用");
  });

  it("expense with invoice paid from bank or unpaid to supplier", async () => {
    const fetchMock = stubApi(base("owner", { [`POST ${API}/expenses`]: () => json(422, { error: { code: "payload_invalid", message: "這個類別不能用來登記費用。" } }) }));
    const { wrapper } = await mountApp("/erp/money/expenses/new");
    await wrapper.get("[data-testid=expense-category]").setValue("a-6112");
    await wrapper.get("[data-testid=expense-description]").setValue("11 月房租");
    await wrapper.get("[data-testid=expense-amount]").setValue("21000");
    await wrapper.get("[data-testid=expense-has-invoice]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=expense-invoice-no]").setValue("AB12345678");
    await wrapper.get("[data-testid=expense-seller-tax-id]").setValue("12345675");
    await wrapper.get("[data-testid=expense-invoice-format]").setValue("e_invoice");
    await wrapper.get("[data-testid=expense-pay-from]").setValue("b1");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/expenses`)[0])).toMatchObject({
      evidence: "invoice",
      invoice_no: "AB12345678",
      seller_tax_id: "12345675",
      invoice_format: "e_invoice",
      paid: "paid",
      pay_from: "bank",
      bank_account_id: "b1",
    });
    // 後端錯誤照登
    expect(wrapper.get("[data-testid=expense-form-error-message]").text()).toBe("這個類別不能用來登記費用。");

    // 還沒付：選付給哪個供應商，不送付款帳戶
    await wrapper.get("[data-testid=expense-paid-no]").setValue(true);
    await settle();
    expect(wrapper.find("[data-testid=expense-pay-from]").exists()).toBe(false);
    await wrapper.get("[data-testid=expense-supplier-select]").setValue("s9");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    const second = bodyOf(callsTo(fetchMock, `${API}/expenses`)[1]);
    expect(second).toMatchObject({ paid: "unpaid", supplier_id: "s9" });
    expect(second).not.toHaveProperty("pay_from");
    expect(second).not.toHaveProperty("bank_account_id");
  });

  it("expense invoice date and tax-included flag come from backend options", async () => {
    const options = {
      ...OPTIONS,
      invoice_formats: [
        { value: "e_invoice", label: "電子發票（後端）", tax_included_label: null, tax_included_default: false },
        { value: "cash_register_duplicate", label: "二聯式收銀機（後端）", tax_included_label: "金額含稅（後端）", tax_included_default: true },
        { value: "other_with_tax", label: "其他憑證（後端）", tax_included_label: "金額含稅（後端）", tax_included_default: false },
      ],
    };
    const fetchMock = stubApi(base("owner", { "/api/v1/erp/options": options, [`POST ${API}/expenses`]: { result: "e9" } }));
    const { wrapper } = await mountApp("/erp/money/expenses/new");
    await wrapper.get("[data-testid=expense-category]").setValue("a-6112");
    await wrapper.get("[data-testid=expense-description]").setValue("高鐵票");
    await wrapper.get("[data-testid=expense-amount]").setValue("1490");
    await wrapper.get("[data-testid=expense-has-invoice]").setValue(true);
    await settle();
    await wrapper.get("[data-testid=expense-invoice-no]").setValue("THSR0001");
    await wrapper.get("[data-testid=expense-seller-tax-id]").setValue("12345675");
    // 電子發票不能勾「金額含稅」：沒有勾選框，也不送
    await wrapper.get("[data-testid=expense-invoice-format]").setValue("e_invoice");
    await settle();
    expect(wrapper.find("[data-testid=expense-tax-included]").exists()).toBe(false);
    // 二聯式收銀機：勾選框的文字與預設都照後端
    await wrapper.get("[data-testid=expense-invoice-format]").setValue("cash_register_duplicate");
    await settle();
    const box = wrapper.get("[data-testid=expense-tax-included]");
    expect((box.element as HTMLInputElement).checked).toBe(true);
    expect((box.element.closest("label") as HTMLLabelElement).textContent?.trim()).toBe("金額含稅（後端）");
    // 其他憑證：預設不勾，使用者自己勾
    await wrapper.get("[data-testid=expense-invoice-format]").setValue("other_with_tax");
    await settle();
    expect((wrapper.get("[data-testid=expense-tax-included]").element as HTMLInputElement).checked).toBe(false);
    await wrapper.get("[data-testid=expense-tax-included]").setValue(true);
    await wrapper.get("[data-testid=expense-invoice-date]").setValue("2026-10-28");
    await wrapper.get("[data-testid=expense-pay-from]").setValue("cash");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/expenses`)[0])).toMatchObject({
      invoice_format: "other_with_tax",
      invoice_date: "2026-10-28",
      amount_includes_tax: true,
    });
  });

  it("unknown invoice_format from the URL is ignored and not sent", async () => {
    const fetchMock = stubApi(base("owner", { [`POST ${API}/expenses`]: { result: "e9" } }));
    const { wrapper } = await mountApp("/erp/money/expenses/new?import_row_id=r1&amount=1050&invoice_no=AB12345678&seller_tax_id=12345675&invoice_format=mystery");
    await settle();
    // 不認得的種類清掉，讓使用者自己選（T22 R-m1）
    expect((wrapper.get("[data-testid=expense-invoice-format]").element as HTMLSelectElement).value).toBe("");
    await wrapper.get("[data-testid=expense-category]").setValue("a-6112");
    await wrapper.get("[data-testid=expense-description]").setValue("茶葉");
    await wrapper.get("[data-testid=expense-pay-from]").setValue("cash");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/expenses`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=expense-form-error-message]").text()).toContain("請選擇發票是哪一種");
    await wrapper.get("[data-testid=expense-invoice-format]").setValue("e_invoice");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/expenses`)[0])).toMatchObject({ invoice_format: "e_invoice", import_row_id: "r1" });
  });

  it("expense photo upload", async () => {
    let upload: (() => Response) | { result: string } = { result: "att1" };
    const fetchMock = stubApi(
      base("owner", {
        [`POST ${API}/attachments`]: () => (typeof upload === "function" ? upload() : json(200, upload)),
        [`POST ${API}/expenses`]: { result: "e1" },
        [`${API}/expenses/e1`]: docOut("acc_expense", "e1", { category_label: "租金支出", description: "房租", amount: 21000, payment_label: "已用現金付", hint: null, attachments: [{ id: "att1", file_name: "發票.jpg", mime: "image/jpeg" }] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/expenses/new");
    const input = wrapper.get("[data-testid=attachment-file]");
    // 手機上直接開相機
    expect(input.attributes("accept")).toBe("image/*,application/pdf");
    expect(input.attributes("capture")).toBe("environment");

    const choose = async (file: File) => {
      Object.defineProperty(input.element, "files", { value: [file], configurable: true });
      const before = callsTo(fetchMock, `${API}/attachments`).length;
      await input.trigger("change");
      // 讀檔是非同步：等到上傳請求送出（被前端擋下的檔案不會送，等到逾時後由斷言判斷）
      await waitFor(() => callsTo(fetchMock, `${API}/attachments`).length > before, 1500);
    };
    await choose(new File([new Uint8Array([0xff, 0xd8, 0xff, 0xe0])], "發票.jpg", { type: "image/jpeg" }));
    const [up] = callsTo(fetchMock, `${API}/attachments`);
    expect(bodyOf(up)).toEqual({ file_name: "發票.jpg", content_base64: "/9j/4A==" });
    expect(wrapper.get("[data-testid=attachment-list]").text()).toContain("發票.jpg");

    // 太大的檔案：照登後端訊息
    upload = () => json(413, { error: { code: "file_too_large", message: "照片超過 10 MB，請改用手機的「縮小」或重拍一張。" } });
    await choose(new File([new Uint8Array([1, 2, 3])], "很大.jpg", { type: "image/jpeg" }));
    expect(wrapper.get("[data-testid=attachment-error-message]").text()).toBe("照片超過 10 MB，請改用手機的「縮小」或重拍一張。");
    expect(wrapper.get("[data-testid=attachment-list]").text()).not.toContain("很大.jpg");

    await wrapper.get("[data-testid=expense-category]").setValue("a-6112");
    await wrapper.get("[data-testid=expense-description]").setValue("房租");
    await wrapper.get("[data-testid=expense-amount]").setValue("21000");
    await wrapper.get("[data-testid=expense-pay-from]").setValue("cash");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/expenses`)[0]).attachment_ids).toEqual(["att1"]);
    expect(wrapper.get("[data-testid=expense-attachments]").text()).toContain("發票.jpg");
  });

  it("a blocked popup shows a link instead of leaving the page", async () => {
    vi.stubGlobal("open", vi.fn(() => null));
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:att1"), revokeObjectURL: vi.fn() }));
    const before = window.location.href;
    stubApi(
      base("owner", {
        [`${API}/expenses/e1`]: docOut("acc_expense", "e1", { category_label: "租金支出", description: "房租", amount: 21000, payment_label: "已用現金付", hint: null, attachments: [{ id: "att1", file_name: "發票.jpg", mime: "image/jpeg" }] }),
        [`${API}/attachments/att1`]: () => new Response(new Blob(["x"], { type: "image/jpeg" }), { status: 200 }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/expenses/e1");
    await wrapper.get("[data-testid=expense-attachment-att1]").trigger("click");
    await settle();
    // 不離開目前的頁面
    expect(window.location.href).toBe(before);
    expect(wrapper.find("[data-testid=page-expense]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=expense-attachment-blocked]").text()).toContain("瀏覽器擋住了新分頁");
    const link = wrapper.get("[data-testid=expense-attachment-link]");
    expect(link.attributes("href")).toBe("blob:att1");
    expect(link.attributes("target")).toBe("_blank");
    wrapper.unmount();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:att1");
  });

  it("balances tabs and aging", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [agingUrl("ar")]: aging(),
        [agingUrl("ap")]: aging({ rows: [], totals: { current: 0, d1_30: 0, d31_60: 0, d61_90: 0, d90_plus: 0, total: 0 }, create_actions: [{ verb: "create", label: "新增付款", to: "/erp/money/payments/new" }] }),
        [`${API}/ar/statement?party_kind=customer&party_id=c1`]: STATEMENT,
      }),
    );
    let { wrapper } = await mountApp("/erp/money/balances");
    expect(wrapper.get("[data-testid=balances-tabs]").findAll("[role=tab]").map((t) => t.text())).toEqual(["客戶欠我們", "我們欠供應商"]);
    // 欄名照後端的 columns
    expect(wrapper.get("[data-testid=balances-table]").findAll("thead th").map((t) => t.text())).toEqual(["名稱", ...COLUMNS.map((c) => c.label), "合計"]);
    const row = wrapper.get("[data-testid=balances-row-c1]");
    const cells = row.findAll("td");
    expect(cells.map((c) => c.text())).toEqual(["好客商行", "5,000", "3,000", "—", "—", "2,000", "10,000"]);
    // 逾期金額醒目顯示，未到期的不會
    expect(cells[1].classes()).not.toContain("money-overdue");
    expect(cells[2].classes()).toContain("money-overdue");
    expect(cells[5].classes()).toContain("money-overdue");
    expect(wrapper.get("[data-testid=balances-totals]").text()).toContain("23,000");
    expect(wrapper.get("[data-testid=balances-create]").text()).toBe("新增收款");
    // 對帳單
    await wrapper.get("[data-testid=balances-statement-c1]").trigger("click");
    await settle();
    const st = wrapper.get("[data-testid=statement-c1]");
    expect(st.text()).toContain("SO-202611-0001");
    expect(st.text()).toContain("期末 10,000 元");
    // 另一個頁籤
    await wrapper.get("[data-testid=balances-tab-ap]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, agingUrl("ap"), "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=balances-empty]").text()).toBe("目前沒有欠款。");
    expect(wrapper.get("[data-testid=balances-create]").text()).toBe("新增付款");
    wrapper.unmount();
    document.body.innerHTML = "";

    // 業務：後端只給「客戶欠我們」一個頁籤，畫面就只有它；沒有新增收款（後端不給 create_actions），也不讀應付帳齡
    resetClient();
    const salesMock = stubApi(base("sales", { [VIEWS_URL]: [{ key: "ar", label: "客戶欠我們" }], [agingUrl("ar")]: aging({ create_actions: [] }), [agingUrl("ap")]: aging() }));
    ({ wrapper } = await mountApp("/erp/money/balances"));
    expect(wrapper.get("[data-testid=balances-tabs]").findAll("[role=tab]").map((t) => t.text())).toEqual(["客戶欠我們"]);
    expect(wrapper.find("[data-testid=balances-create]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=balances-row-c1]").exists()).toBe(true);
    expect(callsTo(salesMock, agingUrl("ap"), "GET")).toHaveLength(0);
  });

  it("receipt list create button comes from backend", async () => {
    stubApi(
      base("owner", {
        [`${API}/receipts?limit=50`]: { items: [{ id: "r1", doc_no: "RC-202611-0001", doc_date: "2026-11-05", status: "posted", status_label: "已確認（後端）", party_name: "好客商行", total: 17500 }], next_cursor: null, create_actions: [{ verb: "create", label: "新增收款" }] },
      }),
    );
    let { wrapper } = await mountApp("/erp/money/receipts");
    expect(wrapper.get("[data-testid=receipt-create]").text()).toBe("新增收款");
    expect(wrapper.get("[data-testid=receipt-create]").attributes("href")).toBe("/erp/money/receipts/new");
    expect(wrapper.get("[data-testid=doc-row]").text()).toContain("已確認（後端）");
    wrapper.unmount();
    document.body.innerHTML = "";

    resetClient();
    stubApi(base("sales", { [`${API}/receipts?limit=50`]: { items: [], next_cursor: null, create_actions: [] } }));
    ({ wrapper } = await mountApp("/erp/money/receipts"));
    expect(wrapper.find("[data-testid=receipt-create]").exists()).toBe(false);
  });

  it("checks clear and bounce from backend actions", async () => {
    const fetchMock = stubApi(
      base("owner", {
        [`${API}/checks`]: {
          items: [
            { id: "k1", direction: "in", direction_label: "收到的票（後端）", check_no: "AB0001234", due_date: "2026-12-31", amount: 15750, party_name: "好客商行", status: "holding", status_label: "還沒兌現（後端）", receipt_id: "r1", payment_id: null, row_version: 4, actions: [{ verb: "clear", label: "兌現" }, { verb: "bounce", label: "退票" }, { verb: "mystery", label: "看不懂" }] },
            { id: "k2", direction: "out", direction_label: "開出的票（後端）", check_no: "CD0009999", due_date: "2026-11-30", amount: 8000, party_name: "大同茶行", status: "cleared", status_label: "已兌現（後端）", receipt_id: null, payment_id: "p1", row_version: 2, actions: [] },
          ],
        },
        [`POST ${API}/checks/k1/clear`]: { result: "k1" },
        [`POST ${API}/checks/k1/bounce`]: err(409, "check_status", "這張票已經兌現了，不能再退票。"),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/checks");
    expect(wrapper.get("[data-testid=check-row-k1]").text()).toContain("還沒兌現（後端）");
    expect(wrapper.find("[data-testid=check-mystery-k1]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=check-row-k2]").findAll("button")).toHaveLength(0);

    await wrapper.get("[data-testid=check-clear-k1]").trigger("click");
    await wrapper.get("[data-testid=check-panel]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${API}/checks/k1/clear`)).toHaveLength(0);
    await wrapper.get("[data-testid=check-bank]").setValue("b1");
    await wrapper.get("[data-testid=check-date]").setValue("2026-12-31");
    await wrapper.get("[data-testid=check-panel]").trigger("submit");
    await settle();
    const [clear] = callsTo(fetchMock, `${API}/checks/k1/clear`);
    expect(bodyOf(clear)).toEqual({ bank_account_id: "b1", date: "2026-12-31" });
    expect(header(clear, "If-Match-Record")).toBe("4");

    await wrapper.get("[data-testid=check-bounce-k1]").trigger("click");
    await wrapper.get("[data-testid=check-reason]").setValue("存款不足");
    await wrapper.get("[data-testid=check-panel]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/checks/k1/bounce`)[0])).toMatchObject({ reason: "存款不足" });
    expect(wrapper.get("[data-testid=check-error-message]").text()).toBe("這張票已經兌現了，不能再退票。");
  });

  it("customer page shows balance", async () => {
    const BAL = `${API}/party-balance?party_kind=customer&party_id=c1`;
    const crm = {
      "/api/v1/crm/records?collection=customers&limit=50": { items: [customer("c1")], next_cursor: null },
      "/api/v1/crm/customers/c1/profile": () => json(404, { error: { code: "profile_missing", message: "沒有交易資料" } }),
      [BAL]: { receivable: 23000, payable: 0, advance: 0, prepaid: 0, overdue: 5000 },
    };
    const fetchMock = stubApi(base("owner", crm));
    let { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-profile-c1]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=party-balance]").text()).toBe("目前未收 23,000 元，其中逾期 5,000 元");
    expect(callsTo(fetchMock, BAL, "GET")).toHaveLength(1);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 沒有 arap:read（倉管）：不呼叫、不顯示
    resetClient();
    const whMock = stubApi(base("warehouse", crm));
    ({ wrapper } = await mountApp("/m/crm"));
    await wrapper.get("[data-testid=crm-profile-c1]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=profile-form]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=party-balance]").exists()).toBe(false);
    expect(callsTo(whMock, BAL, "GET")).toHaveLength(0);
  });
});
