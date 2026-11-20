import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AccountOut } from "../src/api/types";
import { invalidateChart } from "../src/modules/accounting/production/components/useChart";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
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
const OPENING = `${API}/opening`;

function acc(code: string, name: string, over: Partial<AccountOut> = {}): AccountOut {
  return {
    id: `a-${code}`,
    code,
    name,
    parent_id: null,
    category: "asset",
    category_label: null,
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
    acc("1111", "庫存現金", { system_roles: ["cash"] }),
    acc("1231", "商品存貨", { system_roles: ["inventory_goods"] }),
    acc("3110", "普通股股本", { category: "equity", normal_side: "credit", explanation: "老闆投入公司的資本" }),
    acc("3351", "累積盈虧", { category: "equity", normal_side: "credit" }),
  ],
};

const MATCH = "存貨期初金額 120,000 元與庫存期初開帳單的 120,000 元相符";

const STEPS = [
  { key: "chart", title: "確認科目表", why: "期初餘額要記在正確的科目", status: "done", status_label: "完成（後端）", required: true, summary: "", fix: { label: "打開科目表", to: "/erp/accounting/accounts" } },
  { key: "bank_accounts", title: "新增銀行帳戶", why: "銀行裡的錢要分帳戶記", status: "done", status_label: "完成（後端）", required: false, summary: "已有 1 個銀行帳戶", fix: { label: "新增銀行帳戶", to: "/erp/accounting/bank-accounts" } },
  { key: "balances", title: "輸入期初餘額", why: "帳要從正確的起點開始", status: "todo", status_label: "還沒做（後端）", required: true, summary: "", fix: null },
  { key: "done", title: "完成", why: "過帳後才能開始記帳", status: "todo", status_label: "還沒做（後端）", required: true, summary: "", fix: null },
];

function status(over: Record<string, unknown> = {}) {
  return {
    state: "draft",
    voucher_id: null,
    lines: [
      { account: { id: "a-1111", code: "1111", name: "庫存現金" }, debit: 30000, credit: 0 },
      { account: { id: "a-3110", code: "3110", name: "普通股股本" }, debit: 0, credit: 100000 },
    ],
    control: [{ role: "inventory_goods", label: "商品存貨", amount: 120000, user_amount: 120000, diff: 0, message: MATCH }],
    debit_total: 150000,
    credit_total: 100000,
    row_version: 2,
    steps: STEPS,
    state_label: "還在輸入（後端）",
    actions: [
      { verb: "save", label: "先儲存" },
      { verb: "post", label: "儲存並過帳開帳傳票" },
      { verb: "skip", label: "從今天開始，沒有期初餘額" },
    ],
    ...over,
  };
}

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": { item_types: [] },
    [`${API}/accounts`]: CHART,
    [OPENING]: status(),
    ...over,
  };
}

const err = (status: number, code: string, message: string) => () => json(status, { error: { code, message } });

describe("opening wizard", () => {
  it("control lines readonly with inventory message", async () => {
    stubApi(base());
    const { wrapper } = await mountApp("/erp/accounting/opening");
    const wf = wrapper.get("[data-testid=opening-wf]");
    expect(wf.get("[data-testid=opening-wf-step-chart]").text()).toContain("確認科目表");
    expect(wf.get("[data-testid=opening-wf-step-bank_accounts]").text()).toContain("新增銀行帳戶");
    expect(wf.get("[data-testid=opening-wf-step-balances]").text()).toContain("輸入期初餘額");
    expect(wf.get("[data-testid=opening-wf-step-done]").text()).toContain("完成");
    const ctl = wrapper.get("[data-testid=opening-control-inventory_goods]");
    expect(ctl.get("input").attributes("disabled")).toBeDefined();
    expect((ctl.get("input").element as HTMLInputElement).value).toBe("120,000");
    expect(ctl.text()).toContain(MATCH);
    // 統制科目不能在一般列再選一次
    await wrapper.get("[data-testid=opening-add]").trigger("click");
    expect(wrapper.find("[data-testid=opening-picker-opt-1231]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-picker-opt-3351]").exists()).toBe(true);
  });

  it("unbalanced offers suspense", async () => {
    const message = "期初餘額借方 150,000、貸方 100,000，差 50,000 元。常見原因是漏填股本或累積盈虧；不確定時可以先把差額記到『期初待確認』，之後請記帳士調整。";
    let posts = 0;
    const fetchMock = stubApi(
      base("owner", {
        [`PATCH ${OPENING}`]: { result: null },
        [`POST ${OPENING}/post`]: () => (++posts === 1 ? err(422, "opening_unbalanced", message)() : json(200, { result: "v-open" })),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/opening");
    expect(wrapper.find("[data-testid=opening-suspense]").exists()).toBe(false);
    // 改一下股本金額
    await wrapper.get("[data-testid=opening-amount-a-3110]").setValue("100,000");
    await wrapper.get("[data-testid=opening-post]").trigger("click");
    await settle();
    const [put] = callsTo(fetchMock, OPENING, "PATCH");
    expect(bodyOf(put)).toEqual({
      lines: [
        { account_id: "a-1111", debit: 30000, credit: 0 },
        { account_id: "a-3110", debit: 0, credit: 100000 },
      ],
    });
    expect(header(put, "If-Match-Record")).toBe("2");
    expect(bodyOf(callsTo(fetchMock, `${OPENING}/post`)[0])).toEqual({ suspense: false });
    expect(wrapper.get("[data-testid=opening-error-message]").text()).toBe(message);
    const box = wrapper.get("[data-testid=opening-suspense]");
    expect(wrapper.get("[data-testid=opening-suspense-label]").text()).toContain("把差額記到期初待確認");
    await box.setValue(true);
    await wrapper.get("[data-testid=opening-post]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${OPENING}/post`)[1])).toEqual({ suspense: true });
  });

  it("start without opening balances shows backend message", async () => {
    const message = "庫存期初開帳單有 120,000 元的存貨，要先輸入期初餘額，帳才平衡";
    const fetchMock = stubApi(base("owner", { [`POST ${OPENING}/skip`]: err(409, "opening_required", message) }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    await wrapper.get("[data-testid=opening-skip]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${OPENING}/skip`)).toHaveLength(1);
    expect(wrapper.get("[data-testid=opening-error-message]").text()).toBe(message);
  });

  it("posted opening links to the voucher and hides write buttons", async () => {
    stubApi(base("owner", { [OPENING]: status({ state: "posted", state_label: "開帳傳票已過帳（後端）", voucher_id: "v-open", actions: [] }) }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    expect(wrapper.find("[data-testid=opening-post]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-save]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-skip]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-add]").exists()).toBe(false);
    const state = wrapper.get("[data-testid=opening-state]");
    expect(state.text()).toContain("開帳傳票已過帳（後端）");
    expect(state.get("[data-testid=opening-voucher]").attributes("href")).toBe("/erp/accounting/vouchers/v-open");
  });

  it("draft without backend actions is read-only", async () => {
    stubApi(base("bookkeeper", { [OPENING]: status({ actions: [] }) }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    expect(wrapper.get("[data-testid=opening-state]").text()).toContain("還在輸入（後端）");
    expect(wrapper.get("[data-testid=opening-amount-a-1111]").attributes("disabled")).toBeDefined();
    expect(wrapper.find("[data-testid=opening-post]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-save]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=opening-skip]").exists()).toBe(false);
  });

  it("save only and negative balance goes to the other side", async () => {
    const fetchMock = stubApi(base("owner", { [`PATCH ${OPENING}`]: { result: null } }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    await wrapper.get("[data-testid=opening-add]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=opening-picker-opt-3351]").trigger("click");
    // 累積盈虧平常在貸方；累積虧損填負數，換成借方
    await wrapper.get("[data-testid=opening-amount-a-3351]").setValue("-20,000");
    await wrapper.get("[data-testid=opening-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, OPENING, "PATCH");
    expect(bodyOf(patch)).toEqual({
      lines: [
        { account_id: "a-1111", debit: 30000, credit: 0 },
        { account_id: "a-3110", debit: 0, credit: 100000 },
        { account_id: "a-3351", debit: 20000, credit: 0 },
      ],
    });
    expect(callsTo(fetchMock, `${OPENING}/post`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=opening-notice]").text()).toContain("已儲存");
  });

  it("control rows take your own number and send it on the backend account and side", async () => {
    const control = [
      { role: "inventory_goods", label: "商品存貨", account_id: "a-1231", normal_side: "debit", amount: 120000, user_amount: null, diff: 0, message: "存貨期初金額用庫存期初開帳單的 120,000 元（後端）" },
      { role: "ap", label: "應付帳款", account_id: "a-2171", normal_side: "credit", amount: 15750, user_amount: 15000, diff: -750, message: "應付帳款期初金額 15,000 元與期初未沖項目合計的 15,750 元不同（後端）" },
    ];
    const fetchMock = stubApi(base("owner", { [OPENING]: status({ control }), [`PATCH ${OPENING}`]: { result: null } }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    // 已填的數字帶入；系統的金額另外唯讀顯示
    expect((wrapper.get("[data-testid=opening-control-input-ap]").element as HTMLInputElement).value).toBe("15,000");
    expect((wrapper.get("[data-testid=opening-control-input-inventory_goods]").element as HTMLInputElement).value).toBe("");
    await wrapper.get("[data-testid=opening-control-input-inventory_goods]").setValue("118,000");
    await wrapper.get("[data-testid=opening-control-input-ap]").setValue("");
    await wrapper.get("[data-testid=opening-save]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, OPENING, "PATCH")[0])).toEqual({
      lines: [
        { account_id: "a-1231", debit: 118000, credit: 0 },
        // 清掉：送 0 表示沒有填
        { account_id: "a-2171", debit: 0, credit: 0 },
        { account_id: "a-1111", debit: 30000, credit: 0 },
        { account_id: "a-3110", debit: 0, credit: 100000 },
      ],
    });
  });

  it("opening open items are added, edited and removed with backend actions", async () => {
    const ROLES = [
      { role: "ar", label: "應收帳款（後端）", side: "receivable", requires_party: true },
      { role: "other_payable", label: "其他應付款（後端）", side: "payable", requires_party: false },
    ];
    const item = {
      id: "oi1",
      side: "receivable",
      role: "ar",
      role_label: "應收帳款（後端）",
      party_kind: "customer",
      party_id: "c1",
      party_name: "好客商行",
      doc_no: "SO-0901",
      doc_date: "2026-10-20",
      due_date: null,
      invoice_no: null,
      original_amount: 10500,
      amount: 10500,
      open_amount: 10500,
      matched: false,
      actions: [
        { verb: "update_open_item", label: "修改（後端）" },
        { verb: "delete_open_item", label: "移除（後端）" },
      ],
    };
    const late = "期初未沖項目的日期要在開帳日（2026/11/01）或之前（後端）";
    let posts = 0;
    const fetchMock = stubApi(
      base("owner", {
        [OPENING]: status({ open_item_roles: ROLES }),
        [`${OPENING}/open-items`]: { items: [item], create_actions: [{ verb: "add_open_item", label: "新增期初未沖項目（後端）" }] },
        [`POST ${OPENING}/open-items`]: () => (++posts === 1 ? err(422, "payload_invalid", late)() : json(200, { result: "oi2" })),
        [`PATCH ${OPENING}/open-items/oi1`]: { result: "oi1" },
        [`DELETE ${OPENING}/open-items/oi1`]: { result: "oi1" },
        "/api/v1/crm/customers?limit=20": { items: [{ id: "c1", name: "好客商行" }], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/opening");
    const row = wrapper.get("[data-testid=opening-item-oi1]");
    expect(row.text()).toContain("應收帳款（後端）");
    expect(row.text()).toContain("好客商行");
    expect(row.get("[data-testid=opening-item-edit-oi1]").text()).toBe("修改（後端）");

    // 新增：種類選項照後端；日期晚於開帳日時顯示後端訊息
    await wrapper.get("[data-testid=opening-item-add]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=opening-item-role]").findAll("option").map((o) => o.text())).toEqual(["應收帳款（後端）", "其他應付款（後端）"]);
    await wrapper.get("[data-testid=opening-item-role]").setValue("other_payable");
    await wrapper.get("[data-testid=opening-item-doc-no]").setValue("RENT-10");
    await wrapper.get("[data-testid=opening-item-doc-date]").setValue("2026-11-05");
    await wrapper.get("[data-testid=opening-item-open]").setValue("21,000");
    await wrapper.get("[data-testid=opening-item-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${OPENING}/open-items`, "POST")[0])).toEqual({
      side: "payable",
      role: "other_payable",
      party_id: null,
      doc_no: "RENT-10",
      doc_date: "2026-11-05",
      due_date: null,
      invoice_no: null,
      original_amount: 21000,
      open_amount: 21000,
    });
    expect(wrapper.get("[data-testid=opening-item-error-message]").text()).toBe(late);
    await wrapper.get("[data-testid=opening-item-doc-date]").setValue("2026-10-31");
    await wrapper.get("[data-testid=opening-item-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${OPENING}/open-items`, "POST")).toHaveLength(2);
    expect(wrapper.get("[data-testid=opening-items-notice]").text()).toContain("已儲存");

    // 修改：帶入原本的內容，送 PATCH
    await wrapper.get("[data-testid=opening-item-edit-oi1]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=opening-item-open]").element as HTMLInputElement).value).toBe("10,500");
    await wrapper.get("[data-testid=opening-item-open]").setValue("8,000");
    await wrapper.get("[data-testid=opening-item-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${OPENING}/open-items/oi1`, "PATCH")[0])).toMatchObject({
      side: "receivable",
      role: "ar",
      party_id: "c1",
      doc_no: "SO-0901",
      original_amount: 10500,
      open_amount: 8000,
    });

    // 移除要再確認一次
    await wrapper.get("[data-testid=opening-item-remove-oi1]").trigger("click");
    await wrapper.get("[data-testid=opening-item-remove-confirm-oi1]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${OPENING}/open-items/oi1`, "DELETE")).toHaveLength(1);
  });

  it("posted opening can be reversed with a reason from the backend action", async () => {
    const posted = status({
      state: "posted",
      voucher_id: "v-open",
      actions: [{ verb: "reverse", label: "沖回開帳傳票（後端）", hint: "只能在開帳日沖回（後端）" }],
    });
    const fetchMock = stubApi(base("owner", { [OPENING]: posted, [`POST ${OPENING}/reverse`]: { result: "v-rev" } }));
    const { wrapper } = await mountApp("/erp/accounting/opening");
    const section = wrapper.get("[data-testid=opening-reverse]");
    expect(section.text()).toContain("只能在開帳日沖回（後端）");
    await wrapper.get("[data-testid=opening-reverse-submit]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${OPENING}/reverse`)).toHaveLength(0);
    expect(wrapper.get("[data-testid=opening-reverse-error-message]").text()).toContain("請填寫沖回的原因");
    await wrapper.get("[data-testid=opening-reverse-reason]").setValue("漏了應收");
    await wrapper.get("[data-testid=opening-reverse-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${OPENING}/reverse`)[0])).toEqual({ reason: "漏了應收" });
    expect(wrapper.get("[data-testid=opening-notice]").text()).toContain("已沖回");
  });
});
