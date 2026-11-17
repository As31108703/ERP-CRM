import type { VueWrapper } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bookkeepingWordsIn } from "../src/modules/accounting/production/components/plainWords";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { docOut } from "./erpDocHarness";
import { batchOut, installXhr, json, uploadFile } from "./erpRetailHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";
import "../src/modules/accounting/production/BankPage.vue";
import "../src/modules/accounting/production/BankStatementPage.vue";
import "../src/modules/accounting/production/PayoutsPage.vue";
import "../src/modules/accounting/production/PayoutPage.vue";
import "../src/modules/accounting/production/money/ReceiptPage.vue";
import "../src/modules/accounting/production/money/PaymentPage.vue";
import "../src/modules/accounting/production/money/ExpensePage.vue";

beforeEach(() => {
  resetClient();
  installXhr();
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
  invoice_formats: [],
  payout_statuses: [
    { value: "unconfirmed", label: "還沒入帳（後端）" },
    { value: "confirmed", label: "已入帳（後端）" },
  ],
};

const BANKS = {
  items: [
    { id: "b1", bank_code: "012", branch_code: null, account_no: "123456789012", display_name: "台北富邦活存", account_id: "a-1113-01", account_code: "1113-01", opening_date: null, archived_at: null, row_version: 1 },
    { id: "b2", bank_code: "822", branch_code: null, account_no: "555566667777", display_name: "中國信託活存", account_id: "a-1113-02", account_code: "1113-02", opening_date: null, archived_at: null, row_version: 1 },
  ],
};

const HEAD = {
  id: "st1",
  bank_account_id: "b1",
  bank_account_name: "台北富邦活存",
  period_from: "2026-11-01",
  period_to: "2026-11-30",
  opening_balance: 141800,
  closing_balance: 152300,
  line_count: 4,
  unmatched_count: 3,
  imported_at: "2026-12-01T02:00:00Z",
};

const COLUMNS = [
  { key: "txn_date", label: "日期（後端）", numeric: false },
  { key: "summary", label: "摘要（後端）", numeric: false },
  { key: "deposit", label: "存入（後端）", numeric: true },
  { key: "withdrawal", label: "支出（後端）", numeric: true },
  { key: "balance", label: "餘額（後端）", numeric: true },
  { key: "status_label", label: "狀態（後端）", numeric: false },
];

const LINE_ACTIONS = [
  { verb: "receipt", label: "這是客戶付款" },
  { verb: "payment", label: "這是付給供應商" },
  { verb: "expense", label: "這是費用" },
  { verb: "bank_fee", label: "銀行手續費", hint: "記成這個帳戶的銀行手續費（後端）" },
  { verb: "interest_income", label: "利息收入" },
  { verb: "vat_payment", label: "繳營業稅" },
  { verb: "transfer", label: "轉到自己的另一個帳戶" },
  { verb: "platform_payout", label: "平台撥款" },
  { verb: "ignore", label: "忽略" },
  { verb: "mystery", label: "不認得的動作" },
];

function line(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    txn_date: "2026-11-05",
    amount: 10500,
    balance: 152300,
    summary: "貨款 AB12345678",
    memo: null,
    counterparty_account: null,
    status: "unmatched",
    status_label: "還沒對上（後端）",
    suggestions: [],
    matched: null,
    note: null,
    actions: LINE_ACTIONS,
    cells: { txn_date: "2026-11-05", summary: "貨款 AB12345678", deposit: 10500, withdrawal: null, balance: 152300, status_label: "還沒對上（後端）" },
    ...over,
  };
}

const sug = (id: string, confidence: "exact" | "possible", label: string) => ({
  id,
  kind: "receipt",
  confidence,
  confidence_label: confidence === "exact" ? "對到了（後端）" : "可能是，請確認",
  label,
  reason: `理由 ${id}（後端）`,
});

function statement(over: Record<string, unknown> = {}) {
  return {
    statement: HEAD,
    columns: COLUMNS,
    lines: [
      line("l1", { suggestions: [sug("s1", "exact", "沖銷 SH-202611-0012 的應收帳款")], actions: [] }),
      line("l2", { txn_date: "2026-11-07", amount: -15750, summary: "轉帳 PM-202611-0003", suggestions: [sug("s2", "exact", "對上付款單 PM-202611-0003")], actions: [] }),
      line("l3", { txn_date: "2026-11-08", amount: 8400, summary: "匯款", suggestions: [sug("s3", "possible", "沖銷 SH-202611-0020 的應收帳款")] }),
      line("l4", { txn_date: "2026-11-09", amount: -30, summary: "跨行手續費", cells: { txn_date: "2026-11-09", summary: "跨行手續費", deposit: null, withdrawal: 30, balance: 152270, status_label: "還沒對上（後端）" } }),
      line("l5", { status: "matched", status_label: "已對上（後端）", actions: [], matched: { kind: "acc_receipt", id: "r9", doc_no: "RC-202611-0009" } }),
    ],
    ...over,
  };
}

const RECON = {
  period_label: "2026 年 11 月（後端）",
  rows: [
    { key: "book", label: "帳上餘額（後端）", amount: 150000, kind: "line" },
    { key: "outstanding", label: "未兌現付款（後端）", amount: null, kind: "section" },
    { key: "pm1", label: "PM-202611-0004 大同茶行（後端）", amount: 2300, kind: "detail", date: "2026-11-29", link: "/erp/money/payments/p4" },
    { key: "statement", label: "對帳單餘額（後端）", amount: 152300, kind: "line" },
    { key: "difference", label: "差額（後端）", amount: 0, kind: "total" },
  ],
  difference: 0,
};

const STATEMENTS_URL = `${API}/bank-statements?bank_account_id=b1`;
const RECON_URL = `${API}/bank-accounts/b1/reconciliation?period=202611`;

function base(over: Record<string, unknown> = {}, view: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": { ...roleView("owner", C1, "csrf-view", ACC_MODULES), ...view },
    "/api/v1/erp/options": OPTIONS,
    [`${API}/bank-accounts`]: BANKS,
    [`${API}/bank-statements`]: { items: [HEAD] },
    [STATEMENTS_URL]: { items: [HEAD] },
    [`${API}/bank-statements/st1`]: statement(),
    [RECON_URL]: RECON,
    "/api/v1/sales/channel-accounts": [
      { id: "ch1", kind: "shopee", kind_label: "蝦皮", display_name: "蝦皮好客店", external_shop_id: null, default_warehouse_id: null, row_version: 1, archived_at: null },
      { id: "ch2", kind: "momo", kind_label: "momo", display_name: "已停用的店", external_shop_id: null, default_warehouse_id: null, row_version: 1, archived_at: "2026-10-01T00:00:00Z" },
    ],
    ...over,
  };
}

const PAYOUT_HEAD = {
  id: "p1",
  channel_account_id: "ch1",
  channel_name: "蝦皮好客店",
  kind: "payout",
  kind_label: "撥款（後端）",
  statement_key: "SP-20261115-01",
  period_from: "2026-11-01",
  period_to: "2026-11-14",
  payout_date: "2026-11-15",
  net_amount: 42408,
  status: "unconfirmed",
  status_label: "還沒入帳（後端）",
};

const PAYOUT_COLUMNS = [
  { key: "channel_order_no", label: "平台訂單編號（後端）", numeric: false },
  { key: "gross", label: "訂單金額（後端）", numeric: true },
  { key: "net", label: "撥款淨額（後端）", numeric: true },
];

function payoutLine(seq: number, match: string, over: Record<string, unknown> = {}) {
  return {
    line_seq: seq,
    channel_order_no: `2611150000${seq}`,
    line_kind: "order",
    gross: 1200,
    fees: [{ fee_kind: "commission", label: "成交手續費（後端）", amount: 60, raw_name: null, warnings: [] }],
    net: 1140,
    match,
    open_item_id: match === "missing" ? null : `oi${seq}`,
    diff: 0,
    explanation: `第 ${seq} 列的說明（後端）`,
    resolution_options: [],
    cells: { channel_order_no: `2611150000${seq}`, gross: 1200, net: 1140 },
    ...over,
  };
}

function payout(over: Record<string, unknown> = {}) {
  return {
    statement: PAYOUT_HEAD,
    tabs: [
      { key: "exact", label: "完全相符", count: 2 },
      { key: "amount_diff", label: "金額不同", count: 1 },
      { key: "missing", label: "找不到訂單", count: 1 },
    ],
    columns: PAYOUT_COLUMNS,
    lines: [
      payoutLine(1, "exact"),
      payoutLine(2, "exact", {
        fees: [
          { fee_kind: "commission", label: "成交手續費（後端）", amount: 60, raw_name: null, warnings: [] },
          { fee_kind: "other", label: "其他扣款（後端）", amount: 20, raw_name: "活動費", warnings: [{ code: "platform_fee_other", label: "請確認" }] },
        ],
      }),
      payoutLine(3, "amount_diff", {
        diff: 50,
        explanation: "平台分攤了折價券，比應收少 50 元（後端）",
        resolution_options: [
          { value: "sales_allowance", label: "算銷貨折讓（後端）" },
          { value: "platform_fee", label: "算平台費用（後端）" },
        ],
      }),
      payoutLine(4, "missing", {
        explanation: "找不到這張訂單的應收：可能訂單還沒匯入或還沒出貨",
        resolution_options: [{ value: "other_income", label: "先記其他收入（後端）" }],
      }),
    ],
    totals: [
      { key: "gross", label: "訂單金額合計（後端）", amount: 4800 },
      { key: "net", label: "撥款淨額（後端）", amount: 4540 },
    ],
    clearing: { label: "蝦皮待撥款", balance: 12000, explanation: "這裡是錢包裡還沒提領的錢" },
    superseded_by: null,
    warnings: [],
    next_action: { verb: "confirm", label: "確認撥款入帳" },
    secondary_actions: [],
    ...over,
  };
}

const PAYOUTS_URL = `${API}/payouts`;

async function openStatement(over: Record<string, unknown> = {}) {
  const fetchMock = stubApi(base(over));
  const { wrapper, router } = await mountApp("/erp/accounting/bank/st1");
  return { fetchMock, wrapper, router };
}

async function openPanel(wrapper: VueWrapper, verb: string, lineId = "l4"): Promise<void> {
  await wrapper.get(`[data-testid=line-${lineId}-${verb}]`).trigger("click");
  await settle();
}

describe("bank reconciliation", () => {
  it("exact bulk confirm possible single", async () => {
    const { fetchMock, wrapper } = await openStatement({ [`POST ${API}/bank-statements/st1/confirm-matches`]: { result: "st1" } });
    const exact = wrapper.get("[data-testid=recon-exact]");
    const possible = wrapper.get("[data-testid=recon-possible]");
    // exact 在上、possible 在下
    expect(exact.element.compareDocumentPosition(possible.element) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(exact.text()).toContain("沖銷 SH-202611-0012 的應收帳款");
    expect(exact.text()).toContain("理由 s1（後端）");
    expect(exact.text()).not.toContain("SH-202611-0020");
    expect(possible.text()).toContain("可能是，請確認");
    expect(possible.text()).toContain("SH-202611-0020");
    // possible 沒有勾選框，不會跟著整批確認
    expect(possible.find("input[type=checkbox]").exists()).toBe(false);

    await wrapper.get("[data-testid=recon-confirm-all]").trigger("click");
    await settle();
    let calls = callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ suggestion_ids: ["s1", "s2"] });

    // 取消勾選一筆後，整批只送勾選的
    await wrapper.get("[data-testid=recon-pick-s2]").setValue(false);
    await wrapper.get("[data-testid=recon-confirm-all]").trigger("click");
    await settle();
    calls = callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`);
    expect(bodyOf(calls[1])).toEqual({ suggestion_ids: ["s1"] });

    // possible 單獨確認
    await wrapper.get("[data-testid=recon-confirm-s3]").trigger("click");
    await settle();
    calls = callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`);
    expect(bodyOf(calls[2])).toEqual({ suggestion_ids: ["s3"] });
  });

  it("several exact suggestions on one line are not ticked for the user", async () => {
    const { fetchMock, wrapper } = await openStatement({
      [`${API}/bank-statements/st1`]: statement({
        lines: [line("l1", { suggestions: [sug("s1", "exact", "沖銷 A 的應收"), sug("s9", "exact", "沖銷 B 的應收")], actions: [] })],
      }),
      [`POST ${API}/bank-statements/st1/confirm-matches`]: { result: "st1" },
    });
    const pick = (id: string) => (wrapper.get(`[data-testid=recon-pick-${id}]`).element as HTMLInputElement).checked;
    expect(pick("s1")).toBe(false);
    expect(pick("s9")).toBe(false);
    expect((wrapper.get("[data-testid=recon-confirm-all]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=recon-pick-s1]").setValue(true);
    await wrapper.get("[data-testid=recon-pick-s9]").setValue(true);
    // 同一筆明細只能選一個（單選），也可以選「都不是」
    expect(wrapper.get("[data-testid=recon-pick-s1]").attributes("type")).toBe("radio");
    expect(pick("s1")).toBe(false);
    expect(pick("s9")).toBe(true);
    expect(wrapper.get("[data-testid=recon-exact-line-l1]").text()).toContain("貨款 AB12345678");
    await wrapper.get("[data-testid=recon-confirm-all]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`)[0])).toEqual({ suggestion_ids: ["s9"] });
  });

  it("unticked exact suggestion stays unticked after a reload", async () => {
    const { fetchMock, wrapper } = await openStatement({ [`POST ${API}/bank-statements/st1/confirm-matches`]: { result: "st1" } });
    const pick = (id: string) => (wrapper.get(`[data-testid=recon-pick-${id}]`).element as HTMLInputElement).checked;
    await wrapper.get("[data-testid=recon-pick-s2]").setValue(false);
    // 單獨確認另一筆「可能是」→ 頁面重新載入
    await wrapper.get("[data-testid=recon-confirm-s3]").trigger("click");
    await settle();
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/bank-statements/st1`).length).toBeGreaterThan(1);
    expect(pick("s1")).toBe(true);
    expect(pick("s2")).toBe(false);
    await wrapper.get("[data-testid=recon-confirm-all]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`);
    expect(bodyOf(calls[0])).toEqual({ suggestion_ids: ["s3"] });
    expect(bodyOf(calls[1])).toEqual({ suggestion_ids: ["s1"] });
  });

  it("a new suggestion on a line gets the default again", async () => {
    let round = 0;
    const lines = () => [line("l1", { suggestions: round === 0 ? [sug("s1", "exact", "沖銷 A 的應收")] : [sug("s7", "exact", "沖銷 C 的應收")], actions: [] }), line("l3", { txn_date: "2026-11-08", amount: 8400, suggestions: [sug("s3", "possible", "沖銷 B")] })];
    await openStatement({
      [`${API}/bank-statements/st1`]: () => json(200, statement({ lines: lines() })),
      [`POST ${API}/bank-statements/st1/confirm-matches`]: () => {
        round = 1;
        return json(200, { result: "st1" });
      },
    }).then(async ({ wrapper }) => {
      await wrapper.get("[data-testid=recon-pick-s1]").setValue(false);
      await wrapper.get("[data-testid=recon-confirm-s3]").trigger("click");
      await settle();
      expect((wrapper.get("[data-testid=recon-pick-s7]").element as HTMLInputElement).checked).toBe(true);
    });
  });

  it("a line reserved by a draft only links to the draft", async () => {
    const { wrapper } = await openStatement({
      [`${API}/bank-statements/st1`]: statement({
        lines: [line("l4", { amount: -30, actions: [{ verb: "open_draft", label: "開啟草稿", to: "/erp/money/expenses/e7" }] })],
      }),
    });
    const box = wrapper.get("[data-testid=line-l4-actions]");
    expect(box.findAll("button")).toHaveLength(0);
    const link = wrapper.get("[data-testid=line-l4-open_draft]");
    expect(link.text()).toBe("開啟草稿");
    expect(link.attributes("href")).toBe("/erp/money/expenses/e7");
    expect(wrapper.find("[data-testid=line-l4-receipt]").exists()).toBe(false);
  });

  it("line actions open prefilled docs", async () => {
    const { wrapper, router } = await openStatement();
    // 按鈕只照後端給的動作，不認得的不顯示
    const labels = wrapper.findAll("[data-testid=line-l4-actions] button").map((b) => b.text());
    expect(labels).toEqual(["這是客戶付款", "這是付給供應商", "這是費用", "銀行手續費", "利息收入", "繳營業稅", "轉到自己的另一個帳戶", "平台撥款", "忽略"]);
    expect(wrapper.find("[data-testid=line-l5-actions]").exists()).toBe(false);

    await openPanel(wrapper, "receipt", "l3");
    expect(router.currentRoute.value.fullPath).toBe("/erp/money/receipts/new?bank_line_id=l3&date=2026-11-08&amount=8400&bank_account_id=b1");
    expect(wrapper.find("[data-testid=page-receipt]").exists()).toBe(true);
    expect((wrapper.get("[data-testid=receipt-date]").element as HTMLInputElement).value).toBe("2026-11-08");
    expect((wrapper.get("[data-testid=receipt-amount]").element as HTMLInputElement).value).toBe("8,400");
    expect((wrapper.get("[data-testid=receipt-method-bank]").element as HTMLInputElement).checked).toBe(true);
    expect((wrapper.get("[data-testid=receipt-bank]").element as HTMLSelectElement).value).toBe("b1");
    expect(wrapper.find("[data-testid=receipt-bank-line]").exists()).toBe(true);

    // 支出的明細開付款單時金額是正數
    await router.push("/erp/accounting/bank/st1");
    await settle();
    await openPanel(wrapper, "payment");
    expect(router.currentRoute.value.fullPath).toBe("/erp/money/payments/new?bank_line_id=l4&date=2026-11-09&amount=30&bank_account_id=b1");

    await router.push("/erp/accounting/bank/st1");
    await settle();
    await openPanel(wrapper, "expense");
    expect(router.currentRoute.value.fullPath).toBe("/erp/money/expenses/new?bank_line_id=l4&date=2026-11-09&amount=30&bank_account_id=b1");
    expect((wrapper.get("[data-testid=expense-amount]").element as HTMLInputElement).value).toBe("30");
    expect((wrapper.get("[data-testid=expense-pay-from]").element as HTMLSelectElement).value).toBe("b1");
    expect(wrapper.find("[data-testid=expense-bank-line]").exists()).toBe(true);
  });

  it("prefilled receipt sends the bank line id", async () => {
    const fetchMock = stubApi(
      base({
        "/api/v1/crm/customers?limit=20": { items: [{ id: "c1", name: "好客商行" }], next_cursor: null },
        [`${API}/open-items?side=receivable&party_kind=customer&party_id=c1&status=open`]: { items: [] },
        [`${API}/open-items/suggest?side=receivable&party_kind=customer&party_id=c1&amount=8400&fee=0`]: { items: [], usable: 8400, excess_label: null },
        [`POST ${API}/receipts`]: { result: "r1" },
        [`${API}/receipts/r1`]: docOut("acc_receipt", "r1", { party_kind: "customer", party_id: "c1", party_name: "好客商行", method: "bank", method_label: "匯款", bank_account_id: "b1", check_no: null, check_due_date: null, amount: 8400, fee: 0, allocations: [] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/money/receipts/new?bank_line_id=l3&date=2026-11-08&amount=8400&bank_account_id=b1");
    await wrapper.get("[data-testid=receipt-party-select]").setValue("c1");
    await settle();
    await wrapper.get("[data-testid=receipt-form]").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, `${API}/receipts`);
    expect(bodyOf(call)).toMatchObject({ bank_line_id: "l3", doc_date: "2026-11-08", amount: 8400, method: "bank", bank_account_id: "b1" });
  });

  it("prefilled payment and expense send the bank line id, edits never do", async () => {
    const fetchMock = stubApi(
      base({
        "/api/v1/purchasing/suppliers?limit=20": { items: [{ id: "s9", name: "大同茶行" }], next_cursor: null },
        [`${API}/open-items?side=payable&party_kind=supplier&party_id=s9&status=open`]: { items: [] },
        [`${API}/open-items/suggest?side=payable&party_kind=supplier&party_id=s9&amount=30&fee=0`]: { items: [], usable: 30, excess_label: null },
        [`${API}/expense-categories`]: [{ account_id: "a-6135", label: "手續費", explanation: null, recent: true, hint: null }],
        [`POST ${API}/payments`]: { result: "pm1" },
        [`${API}/payments/pm1`]: docOut("acc_payment", "pm1", { party_kind: "supplier", party_id: "s9", party_name: "大同茶行", method: "bank", method_label: "匯款", bank_account_id: "b1", check_no: null, check_due_date: null, amount: 30, fee: 0, allocations: [], secondary_actions: [{ verb: "update", label: "修改" }] }),
        [`PATCH ${API}/payments/pm1`]: { result: "pm1" },
        [`POST ${API}/expenses`]: { result: "e1" },
      }),
    );
    const q = "bank_line_id=l4&date=2026-11-09&amount=30&bank_account_id=b1";
    const { wrapper, router } = await mountApp(`/erp/money/payments/new?${q}`);
    await wrapper.get("[data-testid=payment-party-select]").setValue("s9");
    await settle();
    await wrapper.get("[data-testid=payment-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/payments`)[0])).toMatchObject({ bank_line_id: "l4", amount: 30, method: "bank", bank_account_id: "b1" });
    // 存檔後到單據頁修改：PATCH 不帶 bank_line_id（後端保留原本的）
    expect(router.currentRoute.value.path).toBe("/erp/money/payments/pm1");
    await wrapper.get("[data-testid=payment-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, `${API}/payments/pm1`, "PATCH");
    expect(bodyOf(patch)).not.toHaveProperty("bank_line_id");

    await router.push(`/erp/money/expenses/new?${q}`);
    await settle();
    await wrapper.get("[data-testid=expense-category]").setValue("a-6135");
    await wrapper.get("[data-testid=expense-description]").setValue("跨行手續費");
    await wrapper.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/expenses`)[0])).toMatchObject({ bank_line_id: "l4", amount: 30, paid: "paid", pay_from: "bank", bank_account_id: "b1" });

    // 從帶入的新單據換到一般的新單據：清掉帶入的值
    await router.push("/erp/money/expenses/new");
    await settle();
    expect(wrapper.find("[data-testid=expense-bank-line]").exists()).toBe(false);
    expect((wrapper.get("[data-testid=expense-amount]").element as HTMLInputElement).value).toBe("");
  });

  it("quick options and ignore needs reason", async () => {
    const { fetchMock, wrapper } = await openStatement({
      [`POST ${API}/bank-lines/l4/resolve`]: { result: "l4" },
      [`POST ${API}/bank-lines/l4/ignore`]: { result: "l4" },
    });
    // 銀行手續費：先看說明，再按確認
    await openPanel(wrapper, "bank_fee");
    expect(wrapper.get("[data-testid=line-l4-panel]").text()).toContain("記成這個帳戶的銀行手續費（後端）");
    expect(callsTo(fetchMock, `${API}/bank-lines/l4/resolve`)).toHaveLength(0);
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    let calls = callsTo(fetchMock, `${API}/bank-lines/l4/resolve`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ action: "bank_fee" });

    // 轉到另一個帳戶：只能選別的帳戶，沒選不送出
    await openPanel(wrapper, "transfer");
    const opts = wrapper.findAll("[data-testid=line-l4-to-bank] option").map((o) => o.attributes("value"));
    expect(opts).toEqual(["", "b2"]);
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/bank-lines/l4/resolve`)).toHaveLength(1);
    await wrapper.get("[data-testid=line-l4-to-bank]").setValue("b2");
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    calls = callsTo(fetchMock, `${API}/bank-lines/l4/resolve`);
    expect(bodyOf(calls[1])).toEqual({ action: "transfer", to_bank_account_id: "b2" });

    // 平台撥款：選未封存的通路帳號
    await openPanel(wrapper, "platform_payout");
    const chans = wrapper.findAll("[data-testid=line-l4-channel] option").map((o) => o.attributes("value"));
    expect(chans).toEqual(["", "ch1"]);
    await wrapper.get("[data-testid=line-l4-channel]").setValue("ch1");
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    calls = callsTo(fetchMock, `${API}/bank-lines/l4/resolve`);
    expect(bodyOf(calls[2])).toEqual({ action: "platform_payout", channel_account_id: "ch1" });

    // 忽略：沒填原因不送出
    await openPanel(wrapper, "ignore");
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/bank-lines/l4/ignore`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=line-l4-error]").text()).toContain("原因");
    await wrapper.get("[data-testid=line-l4-reason]").setValue("沖正交易，和 11/10 那筆成對");
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    const ignored = callsTo(fetchMock, `${API}/bank-lines/l4/ignore`);
    expect(ignored).toHaveLength(1);
    expect(bodyOf(ignored[0])).toEqual({ reason: "沖正交易，和 11/10 那筆成對" });
  });

  it("only the preselected suggestion is ticked when two lines pay the same invoice", async () => {
    const { fetchMock, wrapper } = await openStatement({
      [`${API}/bank-statements/st1`]: statement({
        lines: [
          line("l1", { suggestions: [{ ...sug("s1", "exact", "沖銷 A 的應收"), preselected: true }], actions: [] }),
          line("l2", { suggestions: [{ ...sug("s2", "exact", "沖銷 A 的應收"), preselected: false }], actions: [] }),
          line("l6", { suggestions: [sug("s6", "exact", "沖銷 C 的應收")], actions: [] }),
        ],
      }),
      [`POST ${API}/bank-statements/st1/confirm-matches`]: { result: "st1" },
    });
    const pick = (id: string) => (wrapper.get(`[data-testid=recon-pick-${id}]`).element as HTMLInputElement).checked;
    expect(pick("s1")).toBe(true);
    expect(pick("s2")).toBe(false);
    // 後端沒給 preselected 時照舊預設勾選
    expect(pick("s6")).toBe(true);
    await wrapper.get("[data-testid=recon-confirm-all]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/bank-statements/st1/confirm-matches`)[0])).toEqual({ suggestion_ids: ["s1", "s6"] });
  });

  it("rematch comes from the statement actions", async () => {
    const rematch = { verb: "rematch", label: "重新比對（後端）", hint: "重新找一次（後端）" };
    const { fetchMock, wrapper } = await openStatement({
      [`${API}/bank-statements/st1`]: statement({ actions: [rematch, { verb: "unknown_verb", label: "不認得" }] }),
      [`POST ${API}/bank-statements/st1/rematch`]: { result: "st1" },
    });
    const bar = wrapper.get("[data-testid=bank-statement-actions]");
    expect(bar.text()).toContain("重新比對（後端）");
    expect(bar.text()).not.toContain("不認得");
    const loads = () => fetchMock.mock.calls.filter((c) => c[0] === `${API}/bank-statements/st1`).length;
    const before = loads();
    await wrapper.get("[data-testid=bank-statement-rematch]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/bank-statements/st1/rematch`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({});
    expect(loads()).toBeGreaterThan(before);
  });

  it("no rematch button without statement actions", async () => {
    const { wrapper } = await openStatement();
    expect(wrapper.find("[data-testid=bank-statement-actions]").exists()).toBe(false);
  });

  it("a resolved line can be unresolved with a reason", async () => {
    const undo = { verb: "unresolve", label: "取消處理（後端）", hint: "會沖回當時產生的傳票 V-1（後端）" };
    const { fetchMock, wrapper } = await openStatement({
      [`${API}/bank-statements/st1`]: statement({
        lines: [
          line("l4", { actions: [] }),
          line("l5", { status: "matched", status_label: "已對上（後端）", actions: [undo], matched: { kind: "acc_voucher", id: "v1", doc_no: "V-1" } }),
          line("l7", { status: "ignored", status_label: "已忽略（後端）", actions: [] }),
        ],
      }),
      [`POST ${API}/bank-lines/l5/unresolve`]: { result: "l5" },
    });
    // 已處理的明細不在「還沒對上」裡，按鈕在全部明細的最後一欄
    expect(wrapper.get("[data-testid=recon-todo]").text()).not.toContain("取消處理");
    const row = wrapper.get("[data-testid=bank-line-l5]");
    expect(row.text()).toContain("取消處理（後端）");
    expect(wrapper.find("[data-testid=line-l7-actions]").exists()).toBe(false);
    await openPanel(wrapper, "unresolve", "l5");
    expect(wrapper.get("[data-testid=line-l5-panel]").text()).toContain("會沖回當時產生的傳票 V-1（後端）");
    // 沒填原因不送出
    await wrapper.get("[data-testid=line-l5-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${API}/bank-lines/l5/unresolve`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=line-l5-error]").text()).toContain("原因");
    await wrapper.get("[data-testid=line-l5-reason]").setValue("對錯了");
    await wrapper.get("[data-testid=line-l5-confirm]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/bank-lines/l5/unresolve`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ reason: "對錯了" });
  });

  it("backend errors are shown verbatim", async () => {
    const { wrapper } = await openStatement({
      [`POST ${API}/bank-lines/l4/resolve`]: () => json(409, { error: { code: "period_locked", message: "11 月已經結帳，不能再記這筆（後端原文）" } }),
    });
    await openPanel(wrapper, "bank_fee");
    await wrapper.get("[data-testid=line-l4-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=line-l4-error]").text()).toContain("11 月已經結帳，不能再記這筆（後端原文）");
  });

  it("reconciliation ticks when difference is zero", async () => {
    const { wrapper } = await openStatement();
    const panel = wrapper.get("[data-testid=recon-table]");
    expect(panel.text()).toContain("帳上餘額（後端）");
    expect(panel.text()).toContain("PM-202611-0004 大同茶行（後端）");
    expect(wrapper.find("[data-testid=recon-balanced]").exists()).toBe(true);
    const rows = panel.findAll("tbody tr");
    expect(rows[rows.length - 1].text()).toContain("差額（後端）");
    expect(rows[rows.length - 1].find("[data-testid=recon-balanced]").exists()).toBe(true);
    // 清掉月份時不留下舊的表
    await wrapper.get("[data-testid=recon-month]").setValue("");
    await wrapper.get("[data-testid=recon-month]").trigger("change");
    await settle();
    expect(wrapper.find("[data-testid=recon-table]").exists()).toBe(false);
    wrapper.unmount();
    document.body.innerHTML = "";

    const other = await openStatement({ [RECON_URL]: { ...RECON, rows: [...RECON.rows.slice(0, 4), { key: "difference", label: "差額（後端）", amount: -300, kind: "total" }], difference: -300 } });
    expect(other.wrapper.find("[data-testid=recon-balanced]").exists()).toBe(false);
    expect(other.wrapper.get("[data-testid=recon-unbalanced]").text()).toContain("差額 -300 元");
  });

  it("bank pages never show bookkeeping words", async () => {
    stubApi(base({ [`${PAYOUTS_URL}`]: { items: [PAYOUT_HEAD] }, [`${API}/payouts/p1`]: payout() }, { nav_features: ["channel_accounts"] }));
    const words = (w: VueWrapper, sel: string) => bookkeepingWordsIn(w.get(sel).text());

    let { wrapper } = await mountApp("/erp/accounting/bank");
    expect(wrapper.get("[data-testid=bank-statements]").text()).toContain("台北富邦活存");
    expect(words(wrapper, "[data-testid=page-bank]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    ({ wrapper } = await mountApp("/erp/accounting/bank/st1"));
    for (const verb of ["bank_fee", "transfer", "platform_payout", "ignore"]) {
      await openPanel(wrapper, verb);
      expect(words(wrapper, "[data-testid=page-bank-statement]")).toEqual([]);
    }
    wrapper.unmount();
    document.body.innerHTML = "";

    ({ wrapper } = await mountApp("/erp/accounting/payouts"));
    expect(wrapper.get("[data-testid=payouts-list]").text()).toContain("SP-20261115-01");
    expect(words(wrapper, "[data-testid=page-payouts]")).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    ({ wrapper } = await mountApp("/erp/accounting/payouts/p1"));
    for (const tab of ["exact", "amount_diff", "missing"]) {
      await wrapper.get(`[data-testid=payout-tab-${tab}]`).trigger("click");
      await settle();
      expect(words(wrapper, "[data-testid=page-payout]")).toEqual([]);
    }
  });

  it("balance gap problem text", async () => {
    stubApi(
      base({
        "/api/v1/imports/batches/bt1": batchOut({
          id: "bt1",
          kind: "bank_statement",
          fields: [{ key: "date", label: "交易日期", required: true, type: "date", options: null }],
          headers: ["日期", "摘要", "存入", "支出", "餘額"],
          preview: [],
          mapping: { date: 0 },
          summary: { ok: 20, warning: 1, error: 1, existing: 0 },
          rows: [
            { row_no: 12, level: "warning", code: "balance_gap", params: { row_no: 12, expected: 152300, actual: 150300 }, message: "餘額接不上前一列（應為 152,300，檔案是 150,300），這裡可能少了交易，請確認匯出期間", skipped: false },
            { row_no: 15, level: "error", code: "amount_not_integer", params: {}, message: "這份對帳單有小數金額，外幣帳戶第一版不支援", skipped: false },
          ],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/bank");
    // 只有一個未封存帳戶時已經選好；這裡有兩個，選第一個
    await wrapper.get("[data-testid=bank-account]").setValue("b1");
    await settle();
    const xhr = await uploadFile(wrapper, "bt1", "nov.csv");
    expect(xhr.url).toBe("/api/v1/imports/bank_statement/upload");
    expect((JSON.parse(xhr.body ?? "{}") as { params: unknown }).params).toEqual({ bank_account_id: "b1" });
    await settle();
    expect(wrapper.get("[data-testid=import-warnings]").text()).toContain("第 12 列：餘額接不上前一列（應為 152,300，檔案是 150,300），這裡可能少了交易，請確認匯出期間");
    expect(wrapper.get("[data-testid=import-problem-15]").text()).toContain("第 15 列：這份對帳單有小數金額，外幣帳戶第一版不支援");
  });

  it("import wizard takes accepted file types from the backend (.txt for bank statements)", async () => {
    stubApi(
      base({
        "/api/v1/imports/bank_statement/info": { kind: "bank_statement", label: "銀行對帳單", extensions: [".csv", ".xlsx", ".txt"], formats_label: "CSV、Excel（.xlsx） 或 文字檔（.txt）（後端）" },
        "/api/v1/imports/batches/bt1": batchOut({ id: "bt1", kind: "bank_statement" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/bank");
    await settle();
    expect(wrapper.get("[data-testid=import-file]").attributes("accept")).toBe(".csv,.xlsx,.txt");
    expect(wrapper.get("[data-testid=import-formats]").text()).toContain("可以匯入 CSV、Excel（.xlsx） 或 文字檔（.txt）（後端）");
    const xhr = await uploadFile(wrapper, "bt1", "對帳單.TXT");
    expect(xhr.url).toBe("/api/v1/imports/bank_statement/upload");
    expect(wrapper.find("[data-testid=import-error]").exists()).toBe(false);
  });

  it("import wizard refuses a file type the backend did not list", async () => {
    stubApi(base({ "/api/v1/imports/bank_statement/info": { kind: "bank_statement", label: "銀行對帳單", extensions: [".csv"], formats_label: "CSV" } }));
    const { wrapper } = await mountApp("/erp/accounting/bank");
    await settle();
    const input = wrapper.get("[data-testid=import-file]");
    Object.defineProperty(input.element, "files", { value: [new File(["a"], "nov.txt", { type: "text/plain" })], configurable: true });
    await input.trigger("change");
    await settle();
    expect(wrapper.get("[data-testid=import-error]").text()).toBe("只能匯入 CSV，請另存成這種格式再試一次。");
  });

  it("finished import links to the new statement", async () => {
    let done = false;
    const fetchMock = stubApi(
      base({
        "/api/v1/imports/batches/bt1": () => json(200, batchOut({ id: "bt1", kind: "bank_statement", status: done ? "committed" : "checked", result: done ? { statement_id: "st1" } : null })),
        "POST /api/v1/imports/batches/bt1/confirm": () => {
          done = true;
          return json(200, { result: "bt1" });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/bank");
    // 兩個帳戶都沒選：不帶帳戶，由後端依檔案裡的帳號判斷
    const xhr = await uploadFile(wrapper, "bt1", "nov.csv");
    expect((JSON.parse(xhr.body ?? "{}") as { params: unknown }).params).toEqual({});
    await settle();
    await wrapper.get("[data-testid=import-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/imports/batches/bt1/confirm")).toHaveLength(1);
    expect(wrapper.get("[data-testid=bank-import-open]").attributes("href")).toBe("/erp/accounting/bank/st1");
    expect(wrapper.get("[data-testid=bank-statement-st1]").attributes("href")).toBe("/erp/accounting/bank/st1");
    expect(bookkeepingWordsIn(wrapper.get("[data-testid=page-bank]").text())).toEqual([]);
  });

  it("list filter is separate from the import account", async () => {
    const fetchMock = stubApi(base());
    const { wrapper } = await mountApp("/erp/accounting/bank");
    await wrapper.get("[data-testid=bank-filter]").setValue("b1");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === STATEMENTS_URL)).toBe(true);
    const xhr = await uploadFile(wrapper, "bt1", "nov.csv");
    expect((JSON.parse(xhr.body ?? "{}") as { params: unknown }).params).toEqual({});
  });
});

describe("payout reconciliation", () => {
  it("payout tabs and other fee flag", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/payouts/p1`]: payout(),
        [`POST ${API}/payouts/p1/confirm`]: { result: "p1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/payouts/p1");
    const tabs = wrapper.findAll("[data-testid^=payout-tab-]").map((t) => t.text());
    expect(tabs).toEqual(["完全相符（2）", "金額不同（1）", "找不到訂單（1）"]);
    // 預設第一個分頁：只有完全相符的列
    let rows = wrapper.get("[data-testid=payout-lines]");
    expect(rows.text()).toContain("第 1 列的說明（後端）");
    expect(rows.text()).not.toContain("平台分攤了折價券");
    // other 費用顯示平台原始欄位名稱並標「請確認」
    const fee = wrapper.get("[data-testid=payout-fee-2-1]");
    expect(fee.text()).toContain("活動費");
    expect(fee.get("[data-testid=payout-fee-flag]").text()).toBe("請確認");
    expect(wrapper.find("[data-testid=payout-fee-1-0] [data-testid=payout-fee-flag]").exists()).toBe(false);
    // 待撥款的說明
    expect(wrapper.get("[data-testid=payout-clearing]").text()).toContain("這裡是錢包裡還沒提領的錢");

    await wrapper.get("[data-testid=payout-tab-amount_diff]").trigger("click");
    await settle();
    rows = wrapper.get("[data-testid=payout-lines]");
    expect(rows.text()).toContain("平台分攤了折價券，比應收少 50 元（後端）");
    expect(rows.text()).not.toContain("第 1 列的說明（後端）");
    await wrapper.get("[data-testid=payout-resolve-3]").setValue("sales_allowance");

    await wrapper.get("[data-testid=payout-tab-missing]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=payout-lines]").text()).toContain("找不到這張訂單的應收：可能訂單還沒匯入或還沒出貨");

    // 確認時把選好的處理方式一起送出（沒選的不送，由後端決定能不能入帳）
    await wrapper.get("[data-testid=payout-action-confirm]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, `${API}/payouts/p1/confirm`);
    expect(bodyOf(call)).toEqual({ resolutions: [{ line_seq: 3, as: "sales_allowance" }] });
  });

  it("payout unresolved error is shown verbatim and redo comes from the backend", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/payouts/p1`]: payout({ superseded_by: { id: "p2" }, warnings: [{ code: "no_statement_key", label: "這份報表沒有撥款編號（後端）" }], secondary_actions: [{ verb: "redo", label: "重做撥款入帳", hint: "會把舊的入帳沖回，再用新版入帳（後端）" }] }),
        [`POST ${API}/payouts/p1/confirm`]: () => json(409, { error: { code: "payout_unresolved", message: "還有 1 列找不到訂單，請先選怎麼處理（後端原文）" } }),
        [`POST ${API}/payouts/p1/redo`]: { result: "p1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/payouts/p1");
    expect(wrapper.get("[data-testid=payout-warnings]").text()).toContain("這份報表沒有撥款編號（後端）");
    expect(wrapper.get("[data-testid=payout-superseded]").attributes("href")).toBe("/erp/accounting/payouts/p2");
    await wrapper.get("[data-testid=payout-action-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=payout-error]").text()).toContain("還有 1 列找不到訂單，請先選怎麼處理（後端原文）");
    expect(wrapper.get("[data-testid=payout-hint-redo]").text()).toContain("會把舊的入帳沖回");
    await wrapper.get("[data-testid=payout-action-redo]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${API}/payouts/p1/redo`)[0])).toEqual({});
  });

  it("payouts list filters and nav only with channel accounts", async () => {
    stubApi(
      base(
        {
          [PAYOUTS_URL]: { items: [PAYOUT_HEAD] },
          [`${PAYOUTS_URL}?channel_account_id=ch1`]: { items: [PAYOUT_HEAD] },
          [`${PAYOUTS_URL}?channel_account_id=ch1&status=confirmed`]: { items: [] },
        },
        { nav_features: ["channel_accounts"] },
      ),
    );
    const { wrapper } = await mountApp("/erp/accounting/payouts");
    const nav = wrapper.get("[data-testid=nav-group-accounting]").text();
    expect(nav).toContain("銀行對帳");
    expect(nav).toContain("撥款對帳");
    expect(wrapper.get("[data-testid=payout-row-p1]").text()).toContain("還沒入帳（後端）");
    expect(wrapper.get("[data-testid=payout-row-p1] a").attributes("href")).toBe("/erp/accounting/payouts/p1");
    const chans = wrapper.findAll("[data-testid=payouts-channel] option").map((o) => o.attributes("value"));
    expect(chans).toEqual(["", "ch1"]);
    await wrapper.get("[data-testid=payouts-channel]").setValue("ch1");
    await settle();
    await wrapper.get("[data-testid=payouts-status]").setValue("confirmed");
    await settle();
    expect(wrapper.find("[data-testid=payout-row-p1]").exists()).toBe(false);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 後端沒給狀態選項時不顯示狀態篩選
    resetClient();
    stubApi(base({ "/api/v1/erp/options": { ...OPTIONS, payout_statuses: undefined }, [PAYOUTS_URL]: { items: [PAYOUT_HEAD] } }, { nav_features: ["channel_accounts"] }));
    const noStatus = await mountApp("/erp/accounting/payouts");
    expect(noStatus.wrapper.find("[data-testid=payouts-status]").exists()).toBe(false);
    expect(noStatus.wrapper.find("[data-testid=payouts-channel]").exists()).toBe(true);
    noStatus.wrapper.unmount();
    document.body.innerHTML = "";

    // 公司沒有未封存的通路帳號：選單沒有「撥款對帳」
    resetClient();
    stubApi(base({}, { nav_features: [] }));
    const again = await mountApp("/erp/accounting/bank");
    const nav2 = again.wrapper.get("[data-testid=nav-group-accounting]").text();
    expect(nav2).toContain("銀行對帳");
    expect(nav2).not.toContain("撥款對帳");
  });
});
