import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";
import "../src/modules/accounting/production/VatPage.vue";
import "../src/modules/accounting/production/InputDocsPage.vue";
import "../src/modules/accounting/production/money/ExpensePage.vue";

beforeEach(() => {
  resetClient();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";
const P = "11512";
const PAGE = `${API}/vat-periods/${P}`;
const NO_SOURCE = "電子發票模組未啟用，銷項發票資料請由記帳士在申報系統填列";

function base(role: Parameters<typeof roleView>[0] = "bookkeeper", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": { item_types: [] },
    ...over,
  };
}

type Obj = Record<string, unknown>;
const step = (key: string, title: string, status = "todo", over: Obj = {}): Obj => ({
  key,
  title,
  why: `${title}的原因（後端）`,
  status,
  status_label: `${status}（後端）`,
  required: true,
  summary: `${title}的狀況（後端）`,
  reasons: [],
  fix: null,
  ack: null,
  ...over,
});

const STEPS = [
  step("months", "月份都已結帳", "done"),
  step("output", "銷項"),
  step("input", "進項"),
  step("differences", "帳與發票的差異"),
  step("compute", "計算"),
  step("files", "下載申報檔"),
  step("filing", "標記已申報"),
];

const FILES = [
  { key: "form401", label: "401 申報書檔（後端）", url: `${PAGE}/files/401`, file_name: "04595257_11512.401" },
  { key: "media", label: "進銷項媒體檔（後端）", url: `${PAGE}/files/media`, file_name: "04595257_11512.TXT" },
  { key: "worksheet", label: "401 試算表 PDF（後端）", url: `${PAGE}/files/worksheet.pdf`, file_name: "401試算表.pdf" },
  { key: "details", label: "進銷項明細 Excel（後端）", url: `${PAGE}/files/details.xlsx`, file_name: "進銷項明細.xlsx" },
];

const DIFFS = [
  { kind: "output", kind_label: "銷項稅額（後端）", amount: 1250, explanation: "蝦皮代收轉付的訂單在出貨時記了銷項稅額，但發票要到下個月開給蝦皮，差 1,250 元，下期會補上", needs_review: false },
  { kind: "output", kind_label: "銷項稅額（後端）", amount: 150, explanation: "門市銷售匯入的發票有 3 張沒有登錄到外部發票（那天的收銀機檔案沒有逐張發票資料，請上傳外部發票檔），差 150 元", needs_review: false },
  { kind: "input", kind_label: "進項稅額（後端）", amount: 37, explanation: "帳上進項稅額比進項憑證多 37 元，原因不明（後端）", needs_review: true },
];

function vatPeriod(over: Obj = {}): Obj {
  return {
    period: P,
    period_label: "115 年 11–12 月（後端）",
    status: "open",
    status_label: "尚未準備（後端）",
    due_date: "2027-01-15",
    days_left: 8,
    steps: STEPS,
    notices: [],
    tables: {
      compute: {
        columns: [
          { key: "label", label: "項目（後端）", numeric: false },
          { key: "amount", label: "金額（後端）", numeric: true },
        ],
        rows: [{ key: "101", cells: { label: "銷項稅額合計（後端）", amount: 49000 } }],
      },
    },
    differences: DIFFS,
    files: FILES,
    needs_carry_forward_in: false,
    actions: [
      { verb: "prepare", label: "準備完成（後端）" },
      { verb: "mark_filed", label: "標記已申報（後端）" },
    ],
    result: { source_registered: true, mixed_exempt: false },
    ...over,
  };
}

function stubDownload() {
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
}
const file = () => () => new Response(new Blob(["x"]), { status: 200 });

describe("vat (401)", () => {
  it("no einvoice module notice", async () => {
    stubDownload();
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: vatPeriod({ result: { source_registered: false, mixed_exempt: false }, notices: [{ step: "output", text: NO_SOURCE }] }),
        [`${PAGE}/files/401`]: file(),
        [`POST ${PAGE}/prepare`]: () => json(200, { result: null }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    expect(wrapper.get("[data-testid=vat-period]").text()).toBe("115 年 11–12 月（後端）");
    expect(wrapper.findAll("[data-testid^=vat-steps-step-]")).toHaveLength(7);
    // 說明在第 2 步（銷項）裡，原文照登
    const output = wrapper.get("[data-testid=vat-steps-step-output]");
    expect(output.get("[data-testid=vat-notice-output]").text()).toBe(NO_SOURCE);
    expect(wrapper.findAll("[data-testid^=vat-notice-]")).toHaveLength(1);
    // 其他步驟照常：計算表、下載、準備完成都能用
    expect(wrapper.get("[data-testid=vat-steps-step-compute]").text()).toContain("銷項稅額合計（後端）");
    expect(wrapper.get("[data-testid=vat-steps-step-compute]").text()).toContain("49,000");
    await wrapper.get("[data-testid=vat-file-form401]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/files/401`, "GET")).toHaveLength(1);
    const prepare = wrapper.get("[data-testid=vat-prepare]");
    expect(prepare.text()).toBe("準備完成（後端）");
    expect(prepare.attributes("disabled")).toBeUndefined();
    await wrapper.get("[data-testid=vat-prepare-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/prepare`)).toHaveLength(1);
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/prepare`)[0])).toEqual({});
  });

  it("differences explained and review flagged", async () => {
    stubApi(base("bookkeeper", { [PAGE]: vatPeriod() }));
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    const step4 = wrapper.get("[data-testid=vat-steps-step-differences]");
    const items = step4.findAll("[data-testid=vat-difference]");
    expect(items).toHaveLength(3);
    for (let i = 0; i < 3; i++) {
      expect(items[i].get("[data-testid=vat-difference-explanation]").text()).toBe(DIFFS[i].explanation);
    }
    expect(items[0].text()).toContain("1,250");
    // 只有後端說 needs_review 的那筆標「請確認」
    expect(items[0].find("[data-testid=vat-difference-review]").exists()).toBe(false);
    expect(items[1].find("[data-testid=vat-difference-review]").exists()).toBe(false);
    expect(items[2].get("[data-testid=vat-difference-review]").text()).toBe("請確認");
  });

  it("downloads and mark filed", async () => {
    stubDownload();
    const routes: Record<string, unknown> = { [PAGE]: vatPeriod(), [`POST ${PAGE}/mark_filed`]: () => json(200, { result: "v-settle" }) };
    for (const f of FILES) routes[f.url] = file();
    const fetchFn = stubApi(base("bookkeeper", routes));
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    const buttons = wrapper.get("[data-testid=vat-steps-step-files]").findAll("[data-testid^=vat-file-]");
    expect(buttons.map((b) => b.text())).toEqual(FILES.map((f) => f.label));
    for (const f of FILES) {
      await wrapper.get(`[data-testid=vat-file-${f.key}]`).trigger("click");
      await settle();
      expect(callsTo(fetchFn, f.url, "GET")).toHaveLength(1);
    }
    // 申報日沒填：不送出
    const form = wrapper.get("[data-testid=vat-steps-step-filing] [data-testid=vat-filed-form]");
    expect(wrapper.get("[data-testid=vat-mark-filed]").text()).toBe("標記已申報（後端）");
    await form.trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/mark_filed`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=vat-filed-error]").text()).toContain("請填申報日");
    // 收執編號選填：沒填就不送
    await wrapper.get("[data-testid=vat-filed-on]").setValue("2027-01-10");
    await form.trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/mark_filed`)[0])).toEqual({ filed_on: "2027-01-10" });
    await wrapper.get("[data-testid=vat-filed-on]").setValue("2027-01-11");
    await wrapper.get("[data-testid=vat-filing-ref]").setValue("A123");
    await wrapper.get("[data-testid=vat-filed-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/mark_filed`)[1])).toEqual({ filed_on: "2027-01-11", filing_ref: "A123" });
  });

  it("re-preparing the first period starts from the stored carry-forward", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: vatPeriod({
          status: "prepared",
          needs_carry_forward_in: true,
          carry_forward_in: 3000,
          actions: [{ verb: "prepare", label: "重新準備（後端）" }],
        }),
        [`POST ${PAGE}/prepare`]: () => json(200, { result: P }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    expect((wrapper.get("[data-testid=vat-carry-in]").element as HTMLInputElement).value).toBe("3000");
    await wrapper.get("[data-testid=vat-prepare-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/prepare`)[0])).toEqual({ carry_forward_in: 3000 });
  });

  it("buttons only from backend actions; first period asks carry-forward; errors verbatim", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: vatPeriod({ needs_carry_forward_in: true, actions: [{ verb: "prepare", label: "準備完成（後端）" }] }),
        [`POST ${PAGE}/prepare`]: () => json(409, { error: { code: "vat_not_ready", message: "12 月還沒結帳，請先結帳（後端）" } }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    expect(wrapper.find("[data-testid=vat-filed-form]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=vat-reopen]").exists()).toBe(false);
    await wrapper.get("[data-testid=vat-carry-in]").setValue("3,000");
    await wrapper.get("[data-testid=vat-prepare-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/prepare`)[0])).toEqual({ carry_forward_in: 3000 });
    expect(wrapper.get("[data-testid=vat-error]").text()).toContain("12 月還沒結帳，請先結帳（後端）");
  });

  it("reopen needs a reason; notices for unknown steps go on top; past due shows only the date", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: vatPeriod({
          status: "filed",
          days_left: -3,
          notices: [{ step: "somewhere_else", text: "沒有對應步驟的提醒（後端）" }],
          actions: [{ verb: "reopen", label: "重新開啟營業稅期（後端）", hint: "會沖回結轉傳票（後端）" }],
        }),
        [`POST ${PAGE}/reopen`]: () => json(200, { result: null }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    expect(wrapper.get("[data-testid=vat-notice]").text()).toBe("沒有對應步驟的提醒（後端）");
    expect(wrapper.get("[data-testid=vat-due]").text()).toBe("截止日 2027-01-15");
    expect(wrapper.find("[data-testid=vat-prepare]").exists()).toBe(false);
    await wrapper.get("[data-testid=vat-reopen]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=vat-reopen-panel]").text()).toContain("會沖回結轉傳票（後端）");
    await wrapper.get("[data-testid=vat-reopen-panel]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/reopen`)).toHaveLength(0);
    await wrapper.get("[data-testid=vat-reopen-reason]").setValue("發現漏了一張進項");
    await wrapper.get("[data-testid=vat-reopen-panel]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/reopen`)[0])).toEqual({ reason: "發現漏了一張進項" });
  });

  it("period list links to each period", async () => {
    stubApi(
      base("bookkeeper", {
        [`${API}/vat-periods`]: [{ period: P, period_label: "115 年 11–12 月（後端）", status: "open", status_label: "尚未準備（後端）", due_date: "2027-01-15", days_left: 8 }],
        [PAGE]: vatPeriod(),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/accounting/vat");
    const link = wrapper.get(`[data-testid=vat-period-${P}]`);
    expect(link.text()).toBe("115 年 11–12 月（後端）");
    await link.trigger("click");
    await settle();
    expect(router.currentRoute.value.path).toBe(`/erp/accounting/vat/${P}`);
  });
});

describe("input invoices", () => {
  const PERIODS = [{ period: P, period_label: "115 年 11–12 月（後端）", status: "open", status_label: "尚未準備（後端）", due_date: "2027-01-15", days_left: 8 }];
  const row = (id: string, over: Obj = {}): Obj => ({
    id,
    seller_tax_id: "12345675",
    seller_name: "大同茶行（後端）",
    invoice_no: `AB${id}`,
    invoice_date: "2026-11-20",
    net: 8000,
    tax: 400,
    status: "not_in_books",
    status_label: "系統沒有（後端）",
    explanation: null,
    actions: [
      { verb: "expense", label: "記為費用（後端）", to: `/erp/money/expenses/new?import_row_id=${id}&date=2026-11-20&amount=8400&invoice_no=AB${id}&seller_tax_id=12345675&invoice_format=e_invoice` },
      { verb: "reject", label: "不是我們的（後端）" },
      { verb: "mystery", label: "不認得的動詞" },
    ],
    ...over,
  });
  const IMPORT = {
    sections: [
      { key: "not_in_books", label: "系統沒有的發票（後端）", rows: [row("r1"), row("r2", { actions: [{ verb: "expense", label: "記為費用（後端）", to: "/erp/money/expenses/new?import_row_id=r2", hint: "只有另外付款的才記為費用（後端）" }, { verb: "reject", label: "不是我們的（後端）" }] })] },
      { key: "amount_mismatch", label: "金額不同（後端）", rows: [] },
      {
        key: "missing_on_platform",
        label: "平台查不到（後端）",
        rows: [row("r3", { status: "missing_on_platform", status_label: "平台查不到（後端）", explanation: "這張發票在財政部平台查不到，可能是對方作廢或還沒上傳", actions: [] })],
      },
    ],
  };
  const DOCS = {
    columns: [
      { key: "invoice_no", label: "發票號碼（後端）", numeric: false },
      { key: "tax", label: "稅額（後端）", numeric: true },
    ],
    items: [
      { id: "d1", status: "active", status_label: "有效", cells: { invoice_no: "XY00000001", tax: 1500 } },
      {
        id: "d2",
        status: "active",
        status_label: "有效",
        row_version: 4,
        amount_includes_tax: false,
        tax_included_label: "金額含稅（後端）",
        actions: [{ verb: "update", label: "修改進項憑證" }],
        cells: { doc_no: "THSR-0001", tax: 71 },
      },
    ],
    missing_receipts: [{ receipt_id: "pr1", doc_no: "PR-202611-0003", supplier_name: "好茶供應", total: 45000, reason: "供應商沒有合法統編（後端）" }],
    missing_receipts_explanation: "補上後才能扣抵（後端）",
    create_actions: [{ verb: "import", label: "匯入大平台進項發票（後端）", to: `/erp/accounting/input-docs/import?vat_period=${P}` }],
  };

  function inputRoutes(over: Obj = {}) {
    return base("bookkeeper", {
      [`${API}/vat-periods`]: PERIODS,
      [`${API}/input-docs?vat_period=${P}`]: DOCS,
      [`${API}/vat/input-import?vat_period=${P}`]: IMPORT,
      ...over,
    });
  }

  it("input import actions", async () => {
    const fetchFn = stubApi(inputRoutes({ [`POST ${API}/vat/input-import/rows/r2/reject`]: () => json(200, { result: null }) }));
    const { wrapper } = await mountApp(`/erp/accounting/input-docs?vat_period=${P}`);
    // 分段名稱與說明來自後端；空的段落不顯示
    expect(wrapper.get("[data-testid=input-section-not_in_books]").text()).toContain("系統沒有的發票（後端）");
    expect(wrapper.get("[data-testid=input-section-amount_mismatch]").isVisible()).toBe(false);
    expect(wrapper.get("[data-testid=input-section-missing_on_platform]").text()).toContain("這張發票在財政部平台查不到，可能是對方作廢或還沒上傳");
    // 不認得的動詞不顯示；連結動詞的提醒照後端顯示
    expect(wrapper.get("[data-testid=input-action-hint-expense-r2]").text()).toBe("只有另外付款的才記為費用（後端）");
    expect(wrapper.find("[data-testid=input-action-hint-expense-r1]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=input-action-mystery-r1]").exists()).toBe(false);
    // 憑證清單與還沒補發票號碼的進貨單
    expect(wrapper.get("[data-testid=input-docs]").text()).toContain("發票號碼（後端）");
    expect(wrapper.get("[data-testid=input-docs]").text()).toContain("1,500");
    expect(wrapper.get("[data-testid=input-missing] a").attributes("href")).toBe("/erp/purchasing/receipts/pr1");
    expect(wrapper.get("[data-testid=input-missing-explanation]").text()).toBe("補上後才能扣抵（後端）");
    expect(wrapper.get("[data-testid=input-import-link]").attributes("href")).toBe(`/erp/accounting/input-docs/import?vat_period=${P}`);

    // 「不是我們的」要填原因
    await wrapper.get("[data-testid=input-action-reject-r2]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=input-panel-r2]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${API}/vat/input-import/rows/r2/reject`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=input-panel-error]").text()).toContain("請填寫為什麼這張不是我們的發票");
    await wrapper.get("[data-testid=input-reject-reason]").setValue("這是隔壁公司的發票");
    await wrapper.get("[data-testid=input-panel-r2]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/vat/input-import/rows/r2/reject`)[0])).toEqual({ reason: "這是隔壁公司的發票" });

    // 「記為費用」是後端組好的連結
    expect(wrapper.get("[data-testid=input-action-expense-r1]").attributes("href")).toBe(
      "/erp/money/expenses/new?import_row_id=r1&date=2026-11-20&amount=8400&invoice_no=ABr1&seller_tax_id=12345675&invoice_format=e_invoice",
    );
  });

  it("tax-included flag on format-22 docs and missing receipt reason", async () => {
    const fetchFn = stubApi(inputRoutes({ [`PATCH ${API}/input-docs/d2`]: () => json(200, { result: "d2" }) }));
    const { wrapper } = await mountApp(`/erp/accounting/input-docs?vat_period=${P}`);
    // 還沒有憑證的原因照後端（T10 R1-m3）
    expect(wrapper.get("[data-testid=input-missing-reason-pr1]").text()).toContain("供應商沒有合法統編（後端）");
    // 只有後端給 tax_included_label 的憑證可以勾「金額含稅」（Ruling T19-m4）
    expect(wrapper.find("[data-testid=input-tax-included-d1]").exists()).toBe(false);
    const box = wrapper.get("[data-testid=input-tax-included-d2]");
    expect(box.element.closest("label")?.textContent).toContain("THSR-0001：金額含稅（後端）");
    await box.setValue(true);
    await settle();
    const [patch] = callsTo(fetchFn, `${API}/input-docs/d2`, "PATCH");
    expect(bodyOf(patch)).toEqual({ amount_includes_tax: true });
    expect(header(patch, "If-Match-Record")).toBe("4");
  });

  it("link to a purchase receipt picks from the backend candidates", async () => {
    const linkRow = row("r4", {
      receipt_candidates: [{ id: "pr7", label: "PR-202611-0007 好茶供應 8,400 元（後端）" }],
      actions: [{ verb: "link_receipt", label: "連到進貨單（後端）" }],
    });
    const fetchFn = stubApi(
      inputRoutes({
        [`${API}/vat/input-import?vat_period=${P}`]: { sections: [{ key: "not_in_books", label: "系統沒有的發票（後端）", rows: [linkRow] }] },
        [`POST ${API}/vat/input-import/rows/r4/link_receipt`]: () => json(200, { result: null }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/input-docs?vat_period=${P}`);
    await wrapper.get("[data-testid=input-action-link_receipt-r4]").trigger("click");
    await settle();
    // 只有一張候選時預先選好
    expect((wrapper.get("[data-testid=input-receipt]").element as HTMLSelectElement).value).toBe("pr7");
    await wrapper.get("[data-testid=input-panel-r4]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/vat/input-import/rows/r4/link_receipt`)[0])).toEqual({ receipt_id: "pr7" });
  });

  it("expense opened from an import row is prefilled and sends import_row_id", async () => {
    const fetchFn = stubApi(
      inputRoutes({
        [`${API}/expense-categories`]: [{ account_id: "a-6112", label: "租金", explanation: null, recent: true, hint: null }],
        [`${API}/bank-accounts`]: { items: [] },
        "/api/v1/erp/options": { item_types: [], invoice_formats: [{ value: "e_invoice", label: "電子發票（後端）" }] },
        [`POST ${API}/expenses`]: () => json(200, { result: "ex1" }),
      }),
    );
    const { wrapper, router } = await mountApp(`/erp/accounting/input-docs?vat_period=${P}`);
    await wrapper.get("[data-testid=input-action-expense-r1]").trigger("click");
    await settle();
    expect(router.currentRoute.value.path).toBe("/erp/money/expenses/new");
    const page = wrapper.get("[data-testid=page-expense]");
    expect((page.get("[data-testid=expense-invoice-format]").element as HTMLSelectElement).value).toBe("e_invoice");
    expect((page.get("[data-testid=expense-date]").element as HTMLInputElement).value).toBe("2026-11-20");
    expect((page.get("[data-testid=expense-invoice-no]").element as HTMLInputElement).value).toBe("ABr1");
    expect((page.get("[data-testid=expense-seller-tax-id]").element as HTMLInputElement).value).toBe("12345675");
    expect((page.get("[data-testid=expense-amount]").element as HTMLInputElement).value).toBe("8,400");
    await page.get("[data-testid=expense-category]").setValue("a-6112");
    await page.get("[data-testid=expense-description]").setValue("11 月茶葉");
    await page.get("[data-testid=expense-paid-no]").setValue(true);
    await page.get("[data-testid=expense-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(fetchFn, `${API}/expenses`)[0]);
    expect(body.import_row_id).toBe("r1");
    expect(body.invoice_no).toBe("ABr1");
    expect(body.amount).toBe(8400);
  });
});

describe("vat output step links to invoices (SP4 Task 14)", () => {
  it("output step links to this period's invoices when einvoice is on", async () => {
    const view = roleView("owner", C1, "csrf-view", [...ACC_MODULES, "einvoice"]);
    stubApi(
      base("owner", {
        "/api/v1/workspace/view": { ...view, permissions: [...view.permissions, "einvoice:read"] },
        [PAGE]: vatPeriod(),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    const link = wrapper.get("[data-testid=vat-steps-step-output]").get("[data-testid=vat-invoices-link]");
    expect(link.attributes("href")).toContain(`/erp/einvoice/invoices?vat_period=${P}`);
  });

  it("monthly vat period links with vat_period too", async () => {
    const view = roleView("owner", C1, "csrf-view", [...ACC_MODULES, "einvoice"]);
    stubApi(base("owner", { "/api/v1/workspace/view": { ...view, permissions: [...view.permissions, "einvoice:read"] }, [`${API}/vat-periods/11511`]: vatPeriod({ period: "11511" }) }));
    const { wrapper } = await mountApp("/erp/accounting/vat/11511");
    expect(wrapper.get("[data-testid=vat-invoices-link]").attributes("href")).toContain("/erp/einvoice/invoices?vat_period=11511");
  });

  it("mark filed shows uncertain filing warning", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: vatPeriod(),
        [`POST ${PAGE}/mark_filed`]: () => json(200, { result: null, warnings: [{ code: "vat_filing_uncertain", label: "這一期還有 1 張折讓單沒有確認結果，申報後請再核對（後端）" }] }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    await wrapper.get("[data-testid=vat-filed-on]").setValue("2027-01-10");
    await wrapper.get("[data-testid=vat-filed-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/mark_filed`)).toHaveLength(1);
    expect(wrapper.get("[data-testid=vat-filing-warning]").text()).toBe("這一期還有 1 張折讓單沒有確認結果，申報後請再核對（後端）");
  });

  it("no invoices link without the einvoice module", async () => {
    stubApi(base("owner", { [PAGE]: vatPeriod() }));
    const { wrapper } = await mountApp(`/erp/accounting/vat/${P}`);
    expect(wrapper.find("[data-testid=vat-invoices-link]").exists()).toBe(false);
  });
});
