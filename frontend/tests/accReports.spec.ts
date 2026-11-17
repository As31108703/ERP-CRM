import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bookkeepingWordsIn } from "../src/modules/accounting/production/components/plainWords";
import { invalidateChart } from "../src/modules/accounting/production/components/useChart";
import { callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { hold } from "./quiet";
import { ACC_MODULES, C1, MFG_MODULES, roleView } from "./prodHarness";
import "../src/modules/accounting/production/BooksPage.vue";
import "../src/modules/accounting/production/ReportsPage.vue";
import "../src/modules/accounting/production/TrialBalancePage.vue";
import "../src/modules/accounting/production/IncomeStatementPage.vue";
import "../src/modules/accounting/production/BalanceSheetPage.vue";
import "../src/modules/accounting/production/EquityChangesPage.vue";
import "../src/modules/accounting/production/money/DashboardPage.vue";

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
  trial_balance_bases: [
    { value: "movement", label: "本期發生額（後端）" },
    { value: "cumulative", label: "累計餘額（後端）" },
  ],
};

/** 臺北的今天與本月（`YYYYMM`），報表預設查本月。 */
function today(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date());
}
const M = today().slice(0, 7).replace("-", "");
const FIRST = `${today().slice(0, 8)}01`;

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}, modules = ACC_MODULES) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", modules),
    "/api/v1/erp/options": OPTIONS,
    ...over,
  };
}

/** 一個數字的追查條件（可以多組）。 */
const drill = (ids: string[]) => [{ account_ids: ids, period_from: M, period_to: M }];

const INCOME = {
  title: "損益表（後端）",
  period_label: "本月（後端）",
  columns: [
    { key: "label", label: "項目（後端）", numeric: false },
    { key: "amount", label: "本期金額（後端）", numeric: true },
  ],
  rows: [
    { key: "revenue", label: "營業收入", level: 0, kind: "subtotal", cells: { amount: 97000 }, drills: { amount: drill(["a-4111", "a-4113"]) } },
    { key: "opex", label: "營業費用", level: 0, kind: "subtotal", cells: { amount: 20000 }, drills: { amount: drill(["a-6112", "a-6116"]) } },
    { key: "net", label: "本期淨利", level: 0, kind: "total", cells: { amount: 17500 } },
  ],
};

function trial(balanced: boolean) {
  return {
    title: "試算表（後端）",
    period_label: "本月（後端）",
    columns: [
      { key: "label", label: "科目（後端）", numeric: false },
      { key: "debit", label: "借方（後端）", numeric: true },
      { key: "credit", label: "貸方（後端）", numeric: true },
    ],
    rows: [
      { key: "a-1111", label: "1111 庫存現金", level: 0, kind: "line", cells: { debit: 5000, credit: 0 }, drills: { debit: drill(["a-1111"]) } },
      { key: "a-4111", label: "4111 銷貨收入", level: 0, kind: "line", cells: { debit: 0, credit: balanced ? 5000 : 4000 }, drills: { credit: drill(["a-4111"]) } },
      { key: "total", label: "合計", level: 0, kind: "total", cells: { debit: 5000, credit: balanced ? 5000 : 4000 } },
    ],
    balanced,
  };
}

const incomeUrl = (over: Record<string, string> = {}) => {
  const p = new URLSearchParams({ from: M, to: M, compare_last_year: "false", include_adjustments: "true", ...over });
  return `${API}/reports/income?${p.toString()}`;
};
const tbUrl = (over: Record<string, string> = {}) => `${API}/reports/trial-balance?${new URLSearchParams({ from: M, to: M, basis: "movement", ...over }).toString()}`;
const drillUrl = (ids: string[]) => `${API}/reports/drill?${new URLSearchParams({ account_ids: ids.join(","), from: M, to: M }).toString()}`;

const DRILL = {
  // 後端的欄位順序：畫面一律把摘要放在第一欄
  columns: [
    { key: "voucher_date", label: "日期（後端）", numeric: false },
    { key: "summary", label: "摘要（後端）", numeric: false },
    { key: "amount", label: "金額（後端）", numeric: true },
  ],
  rows: [
    { voucher_id: "v1", cells: { voucher_date: "2026-11-05", summary: "付 11 月店面租金給王房東", amount: 18000 } },
    { voucher_id: "v2", cells: { voucher_date: "2026-11-20", summary: "繳 11 月電費", amount: 2000 } },
  ],
};

function stubDownload() {
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
}
const file = () => () => new Response(new Blob(["x"]), { status: 200 });

describe("accounting reports", () => {
  it("every number drills down", async () => {
    const fetchFn = stubApi(base("owner", { [incomeUrl()]: INCOME, [drillUrl(["a-6112", "a-6116"])]: DRILL }));
    const { wrapper } = await mountApp("/erp/accounting/reports/income");
    expect(wrapper.get("[data-testid=report-title]").text()).toContain("損益表（後端）");
    // 沒有追查條件的數字（本期淨利）不能點
    expect(wrapper.find("[data-testid=report-cell-net-amount] button").exists()).toBe(false);
    const cell = wrapper.get("[data-testid=report-cell-opex-amount] button");
    expect(cell.text()).toBe("20,000");
    await cell.trigger("click");
    await settle();
    expect(callsTo(fetchFn, drillUrl(["a-6112", "a-6116"]), "GET")).toHaveLength(1);
    const dialog = document.body.querySelector("[data-testid=drill-dialog]")!;
    expect(dialog).not.toBeNull();
    const heads = Array.from(dialog.querySelectorAll("thead th")).map((th) => th.textContent?.trim());
    expect(heads).toEqual(["摘要（後端）", "日期（後端）", "金額（後端）"]);
    const first = dialog.querySelector("tbody tr td")!;
    expect(first.textContent?.trim()).toBe("付 11 月店面租金給王房東");
    expect(first.querySelector("a")?.getAttribute("href")).toBe("/erp/accounting/vouchers/v1");
  });

  it("drill errors are shown verbatim", async () => {
    stubApi(
      base("owner", {
        [incomeUrl()]: INCOME,
        [drillUrl(["a-6112", "a-6116"])]: () => json(422, { error: { code: "payload_invalid", message: "追查的期間不對（後端原文）" } }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/reports/income");
    await wrapper.get("[data-testid=report-cell-opex-amount] button").trigger("click");
    await settle();
    expect(document.body.querySelector("[data-testid=drill-error-message]")?.textContent).toBe("追查的期間不對（後端原文）");
  });

  it("unbalanced trial balance warning", async () => {
    stubApi(base("owner", { [tbUrl()]: trial(false) }));
    let { wrapper } = await mountApp("/erp/accounting/reports/trial-balance");
    const warn = wrapper.get("[data-testid=report-unbalanced]");
    expect(warn.text()).toBe("試算不平衡，這是系統錯誤，請聯絡我們");
    expect(warn.attributes("role")).toBe("alert");
    wrapper.unmount();
    document.body.innerHTML = "";

    resetClient();
    stubApi(base("owner", { [tbUrl()]: trial(true) }));
    ({ wrapper } = await mountApp("/erp/accounting/reports/trial-balance"));
    expect(wrapper.get("[data-testid=report-title]").text()).toContain("試算表（後端）");
    expect(wrapper.find("[data-testid=report-unbalanced]").exists()).toBe(false);
    // 欄名、選項都是後端給的
    expect(wrapper.get("[data-testid=report-table] thead").text()).toContain("借方（後端）");
    expect(wrapper.get("[data-testid=tb-basis]").text()).toContain("累計餘額（後端）");
  });

  it("trial balance page downloads the account balances Excel for the applied periods", async () => {
    stubDownload();
    const from = `${today().slice(0, 4)}01`;
    const balances = (pf: string, pt: string) => `${API}/exports/account-balances.xlsx?${new URLSearchParams({ period_from: pf, period_to: pt }).toString()}`;
    let fail = false;
    const fetchFn = stubApi(
      base("owner", {
        [tbUrl()]: trial(true),
        [tbUrl({ from })]: trial(true),
        [balances(M, M)]: file(),
        [balances(from, M)]: () =>
          fail ? json(422, { error: { code: "query_invalid", message: "查詢條件不正確（後端原文）" } }) : new Response(new Blob(["x"]), { status: 200 }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/reports/trial-balance");
    const button = wrapper.get("[data-testid=tb-account-balances-xlsx]");
    expect(button.text()).toBe("科目餘額表 Excel");
    await button.trigger("click");
    await settle();
    const calls = callsTo(fetchFn, balances(M, M), "GET");
    expect(calls).toHaveLength(1);
    expect(header(calls[0], "X-Company-Id")).toBe(C1);
    // 改了起始月份並查詢後，下載的是新的期間（和畫面上的報表一致）
    await wrapper.get("[data-testid=tb-from]").setValue(`${from.slice(0, 4)}-${from.slice(4)}`);
    await wrapper.get("[data-testid=report-filters]").trigger("submit");
    await settle();
    await wrapper.get("[data-testid=tb-account-balances-xlsx]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, balances(from, M), "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=report-export-error]").exists()).toBe(false);
    // 後端拒絕時照登後端的訊息
    fail = true;
    await wrapper.get("[data-testid=tb-account-balances-xlsx]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=report-export-error]").text()).toBe("查詢條件不正確（後端原文）");
  });

  it("export links", async () => {
    stubDownload();
    const from = `${today().slice(0, 4)}01`;
    const filtered = { from, basis: "cumulative" };
    const fetchFn = stubApi(
      base("owner", {
        [tbUrl()]: trial(true),
        [tbUrl(filtered)]: trial(true),
        [tbUrl({ ...filtered, format: "xlsx" })]: file(),
        [tbUrl({ ...filtered, format: "pdf" })]: file(),
        [incomeUrl()]: INCOME,
        [incomeUrl({ include_adjustments: "false" })]: INCOME,
        [incomeUrl({ include_adjustments: "false", format: "pdf" })]: file(),
      }),
    );
    let { wrapper } = await mountApp("/erp/accounting/reports/trial-balance");
    await wrapper.get("[data-testid=tb-from]").setValue(`${from.slice(0, 4)}-${from.slice(4)}`);
    await wrapper.get("[data-testid=tb-basis]").setValue("cumulative");
    await wrapper.get("[data-testid=report-filters]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, tbUrl(filtered), "GET")).toHaveLength(1);
    await wrapper.get("[data-testid=report-xlsx]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=report-pdf]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, tbUrl({ ...filtered, format: "xlsx" }), "GET")).toHaveLength(1);
    expect(callsTo(fetchFn, tbUrl({ ...filtered, format: "pdf" }), "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=report-export-error]").exists()).toBe(false);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 損益表：「含決算調整」切換跟著篩選條件一起送
    ({ wrapper } = await mountApp("/erp/accounting/reports/income"));
    const adj = wrapper.get("[data-testid=report-include-adjustments]");
    expect((adj.element as HTMLInputElement).checked).toBe(true);
    await adj.setValue(false);
    await settle();
    expect(callsTo(fetchFn, incomeUrl({ include_adjustments: "false" }), "GET")).toHaveLength(1);
    await wrapper.get("[data-testid=report-pdf]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, incomeUrl({ include_adjustments: "false", format: "pdf" }), "GET")).toHaveLength(1);
  });

  it("balance sheet and equity changes use their own filters", async () => {
    const bsUrl = (adj: string) => `${API}/reports/balance-sheet?${new URLSearchParams({ as_of: M, include_adjustments: adj }).toString()}`;
    const year = today().slice(0, 4);
    const sheet = { ...INCOME, title: "資產負債表（後端）", rows: [{ key: "assets", label: "資產合計", level: 0, kind: "total", cells: { amount: 300000 }, drills: { amount: drill(["a-1111"]) } }], check: { assets: 300000, liabilities_equity: 300000, balanced: true } };
    const fetchFn = stubApi(
      base("owner", {
        [bsUrl("true")]: sheet,
        [bsUrl("false")]: sheet,
        [`${API}/reports/equity?fiscal_year=${year}`]: { ...INCOME, title: "權益變動表（後端）" },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/reports/balance-sheet");
    expect(wrapper.get("[data-testid=report-title]").text()).toContain("資產負債表（後端）");
    await wrapper.get("[data-testid=report-include-adjustments]").setValue(false);
    await settle();
    expect(callsTo(fetchFn, bsUrl("false"), "GET")).toHaveLength(1);
    // 切換報表（同一個頁面元件）
    await wrapper.get("[data-testid=report-tab-equity]").trigger("click");
    await settle();
    expect(router.currentRoute.value.path).toBe("/erp/accounting/reports/equity");
    expect(wrapper.get("[data-testid=report-title]").text()).toContain("權益變動表（後端）");
    expect(wrapper.find("[data-testid=report-include-adjustments]").exists()).toBe(false);
  });

  it("books list entries and link to vouchers", async () => {
    const journalUrl = `${API}/books/journal?${new URLSearchParams({ from: FIRST, to: today() }).toString()}`;
    const JOURNAL = {
      title: "日記簿（後端）",
      period_label: "本月（後端）",
      columns: [
        { key: "date", label: "日期（後端）", numeric: false },
        { key: "doc_no", label: "傳票號碼（後端）", numeric: false, link: true },
        { key: "summary", label: "摘要（後端）", numeric: false },
        { key: "debit", label: "借方（後端）", numeric: true },
      ],
      rows: [{ voucher_id: "v1", cells: { date: "2026-11-05", doc_no: "JV-202611-0001", summary: "付租金", debit: 18000 } }],
    };
    stubApi(base("owner", { [journalUrl]: JOURNAL }, [...MFG_MODULES, "accounting"]));
    const { wrapper } = await mountApp("/erp/accounting/books/journal");
    expect(wrapper.get("[data-testid=book-title]").text()).toContain("日記簿（後端）");
    const link = wrapper.get("[data-testid=book-table] tbody a");
    expect(link.text()).toBe("JV-202611-0001");
    expect(link.attributes("href")).toBe("/erp/accounting/vouchers/v1");
    expect(wrapper.get("[data-testid=book-table] tbody").text()).toContain("18,000");
    // 子專案 2 的帳簿入口（模組有啟用才出現）
    const others = wrapper.findAll("[data-testid=books-other] a").map((a) => [a.text(), a.attributes("href")]);
    expect(others).toEqual([
      ["存貨明細帳", "/erp/inventory/ledger"],
      ["在製品明細帳", "/erp/manufacturing/wip-ledger"],
      ["生產日報表", "/erp/manufacturing/daily-report"],
    ]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 沒有製造模組：在製品明細帳、生產日報表不出現
    resetClient();
    stubApi(base("owner", { [journalUrl]: JOURNAL }));
    const again = await mountApp("/erp/accounting/books/journal");
    expect(again.wrapper.findAll("[data-testid=books-other] a").map((a) => a.text())).toEqual(["存貨明細帳"]);
  });

  it("general ledger waits for an account", async () => {
    const CHART = { items: [{ id: "a-1113", code: "1113", name: "銀行存款", parent_id: null, category: "asset", category_label: "資產", normal_side: "debit", postable: true, allows_children: true, system_roles: [], system_role: null, cost_class: null, requires_party: false, explanation: null, archived: false }] };
    const glUrl = `${API}/books/general?${new URLSearchParams({ account_id: "a-1113", from: FIRST, to: today() }).toString()}`;
    const fetchFn = stubApi(base("owner", { [`${API}/accounts`]: CHART, [glUrl]: { title: "總分類帳（後端）", period_label: "", columns: [], rows: [] } }));
    const { wrapper } = await mountApp("/erp/accounting/books/general");
    expect(wrapper.find("[data-testid=book-need-account]").exists()).toBe(true);
    expect(fetchFn.mock.calls.some((c) => String(c[0]).startsWith(`${API}/books/general`))).toBe(false);
    await wrapper.get("[data-testid=book-account-opt-1113]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=report-filters]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, glUrl, "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=book-title]").text()).toContain("總分類帳（後端）");
  });

  it("dashboard shows a loading line, then an empty sentence when the backend gives no cards", async () => {
    let release: () => void = () => undefined;
    const gate = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      base("sales", {
        [`${API}/dashboard`]: async () => {
          await gate;
          return json(200, { sentences: {}, labels: {} });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/money/dashboard");
    expect(wrapper.get("[data-testid=dash-loading]").text()).toBe("讀取中…");
    expect(wrapper.find("[data-testid=dash-empty]").exists()).toBe(false);
    release();
    await settle();
    expect(wrapper.find("[data-testid=dash-loading]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=dash-empty]").text()).toBe("目前沒有你可以看的看板數字。");
  });

  it("dashboard plain sentences", async () => {
    const FULL = {
      revenue_month: 320000,
      gross_margin: { amount: 96000, final: false },
      cash_and_bank: 294450,
      receivable: { total: 123000, overdue: 5000 },
      payable: { total: 45000, due_30: 21000 },
      sentences: {
        revenue_month: "這個月到今天賣了 320,000 元（後端）",
        gross_margin: "成本還沒結算，毛利是暫估",
        cash_and_bank: "現金加銀行存款共 294,450 元（後端）",
        receivable: "客戶還欠我們 123,000 元，其中 5,000 元已經過了約定付款日",
        payable: "我們還欠供應商 45,000 元，30 天內要付 21,000 元（後端）",
      },
      labels: { revenue_month: "本月營收（後端）", gross_margin: "毛利（後端）", cash_and_bank: "現金與銀行（後端）", receivable: "客戶欠我們（後端）", payable: "我們欠別人（後端）" },
    };
    stubApi(base("owner", { [`${API}/dashboard`]: FULL }));
    let { wrapper } = await mountApp("/erp/money/dashboard");
    const cards = wrapper.findAll("[data-testid^=dash-card-]");
    expect(cards).toHaveLength(5);
    for (const key of Object.keys(FULL.sentences)) {
      const card = wrapper.get(`[data-testid=dash-card-${key}]`);
      expect(card.get("[data-testid=dash-sentence]").text()).toBe(FULL.sentences[key as keyof typeof FULL.sentences]);
      expect(card.text()).toContain(FULL.labels[key as keyof typeof FULL.labels]);
    }
    expect(wrapper.get("[data-testid=dash-card-cash_and_bank] [data-testid=dash-amount]").text()).toContain("294,450");
    expect(wrapper.get("[data-testid=dash-card-gross_margin] [data-testid=dash-tentative]").text()).toBe("暫估");
    expect(wrapper.find("[data-testid=dash-card-revenue_month] [data-testid=dash-tentative]").exists()).toBe(false);
    expect(bookkeepingWordsIn(wrapper.get("[data-testid=page-dashboard]").text())).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 成本結算後毛利是定案：不標暫估
    resetClient();
    stubApi(base("owner", { [`${API}/dashboard`]: { ...FULL, gross_margin: { amount: 96000, final: true } } }));
    ({ wrapper } = await mountApp("/erp/money/dashboard"));
    expect(wrapper.find("[data-testid=dash-tentative]").exists()).toBe(false);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 業務（有 arap:read、沒有 purchasing:read）只拿到應收一張：供應商那邊的數字要 purchasing:read（T11 規則）
    resetClient();
    stubApi(
      base("sales", {
        [`${API}/dashboard`]: {
          receivable: FULL.receivable,
          sentences: { receivable: FULL.sentences.receivable },
          labels: { receivable: FULL.labels.receivable },
        },
      }),
    );
    ({ wrapper } = await mountApp("/erp/money/dashboard"));
    expect(wrapper.find("[data-testid=page-dashboard]").exists()).toBe(true);
    expect(wrapper.findAll("[data-testid^=dash-card-]").map((c) => c.attributes("data-testid"))).toEqual(["dash-card-receivable"]);
    expect(bookkeepingWordsIn(wrapper.get("[data-testid=page-dashboard]").text())).toEqual([]);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 另有 purchasing:read（沒有 accounting:read）：應收、應付兩張
    resetClient();
    const salesView = roleView("sales", C1, "csrf-view", ACC_MODULES);
    stubApi(
      base("sales", {
        "/api/v1/workspace/view": { ...salesView, permissions: [...salesView.permissions, "purchasing:read"] },
        [`${API}/dashboard`]: {
          receivable: FULL.receivable,
          payable: FULL.payable,
          sentences: { receivable: FULL.sentences.receivable, payable: FULL.sentences.payable },
          labels: { receivable: FULL.labels.receivable, payable: FULL.labels.payable },
        },
      }),
    );
    ({ wrapper } = await mountApp("/erp/money/dashboard"));
    expect(wrapper.findAll("[data-testid^=dash-card-]").map((c) => c.attributes("data-testid"))).toEqual(["dash-card-receivable", "dash-card-payable"]);
  });

  it("home shows the dashboard summary with arap:read", async () => {
    const SALES_DASH = {
      receivable: { total: 123000, overdue: 5000 },
      sentences: { receivable: "客戶還欠我們 123,000 元（後端）" },
      labels: { receivable: "客戶欠我們（後端）" },
    };
    const fetchFn = stubApi(base("sales", { [`${API}/dashboard`]: SALES_DASH }));
    let { wrapper } = await mountApp("/overview");
    const card = wrapper.get("[data-testid=home-dashboard]");
    expect(card.text()).toContain("客戶還欠我們 123,000 元（後端）");
    expect(card.get("a").attributes("href")).toBe("/erp/money/dashboard");
    expect(callsTo(fetchFn, `${API}/dashboard`, "GET")).toHaveLength(1);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 倉管沒有 arap:read：不讀也不顯示
    resetClient();
    const fn2 = stubApi(base("warehouse", { [`${API}/dashboard`]: SALES_DASH }));
    ({ wrapper } = await mountApp("/overview"));
    expect(wrapper.find("[data-testid=page-production-home]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=home-dashboard]").exists()).toBe(false);
    expect(callsTo(fn2, `${API}/dashboard`, "GET")).toHaveLength(0);
  });
  it("a number can have several drills and the balance sheet check warns", async () => {
    const bsUrl = `${API}/reports/balance-sheet?${new URLSearchParams({ as_of: M, include_adjustments: "true" }).toString()}`;
    const year = today().slice(0, 4);
    const lastYearEnd = `${Number(year) - 1}12`;
    // 累積盈虧：保留盈餘科目的全部期間，加上以前年度的損益科目
    const retained = [
      { account_ids: ["a-3351"], period_from: "000000", period_to: M },
      { account_ids: ["a-4111", "a-6112"], period_from: "000000", period_to: lastYearEnd },
    ];
    const urlOf = (d: (typeof retained)[number]) => `${API}/reports/drill?${new URLSearchParams({ account_ids: d.account_ids.join(","), from: d.period_from, to: d.period_to }).toString()}`;
    const part = (id: string, summary: string) => ({ columns: DRILL.columns, rows: [{ voucher_id: id, cells: { voucher_date: "2025-12-31", summary, amount: 1000 } }] });
    const fetchFn = stubApi(
      base("owner", {
        [bsUrl]: {
          ...INCOME,
          title: "資產負債表（後端）",
          rows: [{ key: "retained", label: "累積盈虧", level: 1, kind: "line", cells: { amount: 52000 }, drills: { amount: retained } }],
          check: { assets: 300000, liabilities_equity: 299000, balanced: false },
        },
        [urlOf(retained[0])]: part("v7", "提列法定盈餘公積"),
        [urlOf(retained[1])]: part("v8", "去年 12 月銷貨"),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/reports/balance-sheet");
    expect(wrapper.get("[data-testid=report-check-unbalanced]").text()).toContain("300,000");
    expect(wrapper.get("[data-testid=report-check-unbalanced]").text()).toContain("299,000");
    expect(wrapper.find("[data-testid=report-unbalanced]").exists()).toBe(false);
    await wrapper.get("[data-testid=report-cell-retained-amount] button").trigger("click");
    await settle();
    expect(callsTo(fetchFn, urlOf(retained[0]), "GET")).toHaveLength(1);
    expect(callsTo(fetchFn, urlOf(retained[1]), "GET")).toHaveLength(1);
    const dialog = document.body.querySelector("[data-testid=drill-dialog]")!;
    const summaries = Array.from(dialog.querySelectorAll("tbody tr")).map((tr) => tr.querySelector("td")?.textContent?.trim());
    expect(summaries).toEqual(["提列法定盈餘公積", "去年 12 月銷貨"]);
  });

  it("income statement compares with last year", async () => {
    const fetchFn = stubApi(base("owner", { [incomeUrl()]: INCOME, [incomeUrl({ compare_last_year: "true" })]: INCOME }));
    const { wrapper } = await mountApp("/erp/accounting/reports/income");
    await wrapper.get("[data-testid=report-compare-last-year]").setValue(true);
    await settle();
    expect(callsTo(fetchFn, incomeUrl({ compare_last_year: "true" }), "GET")).toHaveLength(1);
  });

  it("trial balance without basis options omits basis", async () => {
    const url = `${API}/reports/trial-balance?${new URLSearchParams({ from: M, to: M }).toString()}`;
    const fetchFn = stubApi(base("owner", { "/api/v1/erp/options": { item_types: [] }, [url]: trial(true) }));
    const { wrapper } = await mountApp("/erp/accounting/reports/trial-balance");
    expect(wrapper.find("[data-testid=tb-basis]").exists()).toBe(false);
    expect(callsTo(fetchFn, url, "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=report-title]").text()).toContain("試算表（後端）");
  });

  it("subsidiary ledger by party and book export", async () => {
    stubDownload();
    const CHART = { items: [{ id: "a-1191", code: "1191", name: "應收帳款", parent_id: null, category: "asset", category_label: "資產", normal_side: "debit", postable: true, allows_children: true, system_roles: [], system_role: null, cost_class: null, requires_party: true, explanation: null, archived: false }] };
    const q = { account_id: "a-1191", party_kind: "customer", party_id: "c1", from: FIRST, to: today() };
    const url = `${API}/books/subsidiary?${new URLSearchParams(q).toString()}`;
    const xlsx = `${API}/books/subsidiary?${new URLSearchParams({ ...q, format: "xlsx" }).toString()}`;
    const fetchFn = stubApi(
      base("owner", {
        [`${API}/accounts`]: CHART,
        "/api/v1/crm/customers?limit=20": { items: [{ id: "c1", name: "好客商行" }], next_cursor: null },
        [url]: { title: "明細分類帳（後端）", period_label: "", columns: [], rows: [] },
        [xlsx]: file(),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/books/subsidiary");
    await wrapper.get("[data-testid=book-account-opt-1191]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=book-party-select]").setValue("c1");
    await settle();
    await wrapper.get("[data-testid=report-filters]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, url, "GET")).toHaveLength(1);
    await wrapper.get("[data-testid=book-xlsx]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, xlsx, "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=book-export-error]").exists()).toBe(false);
    // 傳票明細 CSV 只在日記簿
    expect(wrapper.find("[data-testid=book-vouchers-csv]").exists()).toBe(false);
  });

  it("journal downloads the voucher detail csv for the same dates", async () => {
    stubDownload();
    const journalUrl = `${API}/books/journal?${new URLSearchParams({ from: FIRST, to: today() }).toString()}`;
    const csvUrl = (encoding: string) => `${API}/exports/vouchers.csv?${new URLSearchParams({ from: FIRST, to: today(), encoding }).toString()}`;
    const fetchFn = stubApi(
      base("owner", {
        [journalUrl]: { title: "日記簿（後端）", period_label: "", columns: [], rows: [] },
        [csvUrl("utf-8-sig")]: file(),
        [csvUrl("cp950")]: () => new Response(JSON.stringify({ error: { code: "query_invalid", message: "查詢條件不正確（後端）" } }), { status: 422, headers: { "Content-Type": "application/json" } }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/books/journal");
    await wrapper.get("[data-testid=book-vouchers-csv]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, csvUrl("utf-8-sig"), "GET")).toHaveLength(1);
    expect(wrapper.find("[data-testid=book-export-error]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=book-export-notice]").exists()).toBe(false);
    // 失敗時照登後端的訊息
    await wrapper.get("[data-testid=book-vouchers-csv-big5]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, csvUrl("cp950"), "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=book-export-error]").text()).toContain("查詢條件不正確（後端）");
  });

  it("big5 voucher csv shows the backend notice when characters were replaced", async () => {
    stubDownload();
    const journalUrl = `${API}/books/journal?${new URLSearchParams({ from: FIRST, to: today() }).toString()}`;
    const csvUrl = (encoding: string) => `${API}/exports/vouchers.csv?${new URLSearchParams({ from: FIRST, to: today(), encoding }).toString()}`;
    const NOTICE = "有 2 個字 Big5 沒有，已換成「？」（後端）";
    const fetchFn = stubApi(
      base("owner", {
        [journalUrl]: { title: "日記簿（後端）", period_label: "", columns: [], rows: [] },
        [csvUrl("cp950")]: () => new Response(new Blob(["x"]), { status: 200, headers: { "X-Encoding-Replaced": "2", "X-Encoding-Notice": encodeURIComponent(NOTICE) } }),
        [csvUrl("utf-8-sig")]: file(),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/books/journal");
    await wrapper.get("[data-testid=book-vouchers-csv-big5]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, csvUrl("cp950"), "GET")).toHaveLength(1);
    expect(wrapper.get("[data-testid=book-export-notice]").text()).toBe(NOTICE);
    expect(wrapper.find("[data-testid=book-export-error]").exists()).toBe(false);
    // 再下載 UTF-8 版（沒有說明）時提示消失
    await wrapper.get("[data-testid=book-vouchers-csv]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=book-export-notice]").exists()).toBe(false);
  });
});
