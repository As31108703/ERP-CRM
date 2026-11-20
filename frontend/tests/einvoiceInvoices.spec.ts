import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { hold } from "./quiet";
import { docOut } from "./erpDocHarness";
import { einvBase } from "./einvoiceHarness";
import { countdownText } from "../src/modules/einvoice/production/countdown";
import { REVOKE_DELAY_MS } from "../src/lib/download";
import "../src/modules/einvoice/production/InvoicesPage.vue";
import "../src/modules/einvoice/production/InvoiceDetailPage.vue";
import "../src/modules/sales/production/ShipmentPage.vue";
import "../src/modules/sales/production/SalesOrderPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/einvoice";
const INV = "11111111-aaaa-4aaa-8aaa-000000000001";

type Obj = Record<string, unknown>;
function listItem(over: Obj = {}): Obj {
  return {
    id: INV,
    number: "ZZ00000001",
    issued_at: "2026-11-05T10:00:00+08:00",
    buyer_label: "消費者",
    total_amount: 1050,
    status: "issued",
    status_label: "已開立（後端）",
    allowance_total: 0,
    source: { kind: "shipment", id: "s1", doc_no: "SH-202611-0001" },
    deadline_at: null,
    simulated: false,
    ...over,
  };
}

function actions(over: Obj = {}): Obj {
  return {
    void: { allowed: false, mode: null, explanation: null },
    cancel_reissue: { allowed: false, explanation: null },
    allowance: { allowed: false, remaining: 1050 },
    retry: false,
    fix: false,
    issue_draft: false,
    refresh_draft: false,
    proof_pdf: false,
    ...over,
  };
}

function detail(over: Obj = {}): Obj {
  return {
    ...listItem(),
    kind: "b2c",
    period: "11510",
    random_number: "1234",
    buyer_tax_id: null,
    buyer_name: null,
    carrier: { type_label: "手機條碼（後端）", masked: "/AB•••••" },
    donate_npoban: null,
    print_mark: "N",
    tax_type_label: "應稅（後端）",
    remark: null,
    amounts: { sales_amount: 1050, zero_tax_sales_amount: 0, free_tax_sales_amount: 0, tax_amount: 0, total_amount: 1050, net: 1000, tax: 50 },
    lines: [
      { seq: 1, description: "綠茶", qty: "2", unit_price_minor: 30000, amount: 600, tax_type: "1", tax_type_label: "應稅（後端）", remark: null },
      { seq: 2, description: "紅茶", qty: "1", unit_price_minor: 45000, amount: 450, tax_type: "1", tax_type_label: "應稅（後端）", remark: null },
    ],
    allowances: [],
    voids: [],
    reissued_from: null,
    reissued_to: null,
    last_error: null,
    row_version: 4,
    actions: actions(),
    warnings: [],
    ...over,
  };
}

describe("einvoice invoices", () => {
  it("countdown text", () => {
    const deadline = "2026-11-08T00:00:00+08:00";
    const at = (ms: number) => new Date(new Date(deadline).getTime() - ms);
    const H = 3_600_000;
    expect(countdownText(deadline, at(44 * H))).toBe("還有 1 天 20 小時就逾期");
    expect(countdownText(deadline, at(5 * H + 10 * 60_000))).toBe("還有 5 小時就逾期");
    expect(countdownText(deadline, at(40 * 60_000))).toBe("還有 40 分鐘就逾期");
    expect(countdownText(deadline, at(-3 * H))).toBe("已逾期 3 小時");
  });

  it("list defaults to current period and shows simulated tag", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices`]: { items: [listItem({ simulated: true, allowance_total: 500, status_label: "已存證（後端）" }), listItem({ id: "x2", number: null, issued_at: null, buyer_label: "好朋友公司", status_label: "需要處理（後端）" })], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices");
    // 預設本期：不帶期別，由後端決定
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices`)).toBe(true);
    const rows = wrapper.findAll("[data-testid=einv-row]");
    expect(rows).toHaveLength(2);
    expect(rows[0].get("[data-testid=einv-row-simulated]").text()).toBe("模擬");
    expect(rows[0].text()).toContain("不是真的發票");
    expect(rows[0].get("[data-testid=einv-row-status]").text()).toBe("已存證（後端）");
    expect(rows[0].get("[data-testid=einv-row-allowed]").text()).toBe("已折讓 500 元");
    expect(rows[1].find("[data-testid=einv-row-simulated]").exists()).toBe(false);
    expect(rows[1].text()).toContain("尚未配號");
    expect(rows[1].text()).toContain("好朋友公司");
    expect(rows[1].get("[data-testid=einv-row-status]").text()).toBe("需要處理（後端）");
    expect((wrapper.get("[data-testid=einv-period]").element as HTMLSelectElement).value).toBe("");
    expect(wrapper.get("[data-testid=einv-period]").text()).toContain("本期（");

    // 換到上一期：帶期別參數
    const select = wrapper.get("[data-testid=einv-period]");
    const previous = (select.element as HTMLSelectElement).options[1].value;
    expect(previous).toMatch(/^\d{3}(0[2468]|1[02])$/);
    await select.setValue(previous);
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices?period=${previous}`)).toBe(true);
  });

  it("attention item sentence and countdown", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-06T04:00:00+08:00"));
    stubApi(
      einvBase({
        [`${API}/attention`]: {
          items: [
            {
              code: "rejected",
              invoice_id: INV,
              allowance_id: null,
              number: null,
              source_doc_no: "SH-202611-0003",
              title: "買方統編 12345678 的檢查碼不正確。請確認後修改統編再重送。",
              next_step: "修改後按『重送』",
              deadline_at: "2026-11-08T00:00:00+08:00",
            },
          ],
          count: 1,
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    const item = wrapper.get("[data-testid=einv-attention-rejected]");
    expect(item.get("[data-testid=einv-attention-title]").text()).toBe("買方統編 12345678 的檢查碼不正確。請確認後修改統編再重送。");
    expect(item.get("[data-testid=einv-attention-next]").text()).toBe("修改後按『重送』");
    expect(item.get("[data-testid=einv-attention-countdown]").text()).toBe("還有 1 天 20 小時就逾期");
    expect(item.get("[data-testid=einv-attention-link]").attributes("href")).toContain(`/erp/einvoice/invoices/${INV}`);
    expect(wrapper.get("[data-testid=einv-tab-attention]").text()).toContain("（1）");
  });

  it("void dialog explains full allowance for previous period", async () => {
    const explanation = "這張發票是上一期的，不能作廢，系統會改開一張全額折讓單（後端）";
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({ actions: actions({ void: { allowed: true, mode: "allowance", explanation }, allowance: { allowed: true, remaining: 1050 } }) }),
        [`POST ${API}/invoices/${INV}/allowances`]: { result: "al1" },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    // 載具只有遮罩後的號碼
    expect(wrapper.get("[data-testid=einv-carrier]").text()).toBe("手機條碼（後端） /AB•••••");
    await wrapper.get("[data-testid=einv-action-void]").trigger("click");
    await settle();
    const dialog = document.querySelector("[data-testid=einv-dialog]") as HTMLElement;
    const first = dialog.querySelector("p");
    expect(first?.getAttribute("data-testid")).toBe("einv-dialog-explanation");
    expect(first?.textContent).toBe(explanation);
    // 標題寫明是開立全額折讓單，並說出剩餘可折讓額；不用自己填明細
    expect(document.querySelector(".dialog, [role=dialog]")?.textContent).toContain("開立全額折讓單");
    expect(document.querySelector("[data-testid=einv-dialog-remaining]")?.textContent).toContain("這張發票還能折讓 1,050 元（含稅）");
    expect(document.querySelector("[data-testid=einv-allowance-rows]")).toBeNull();
    // 原因必填
    const submit = document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    const reason = document.querySelector("[data-testid=einv-dialog-reason]") as HTMLTextAreaElement;
    reason.value = "客戶要求取消";
    reason.dispatchEvent(new Event("input"));
    await settle();
    expect(submit.disabled).toBe(false);
    submit.click();
    await settle();
    expect(callsTo(fetchMock, `${API}/invoices/${INV}/void`)).toHaveLength(0);
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/allowances`);
    expect(calls).toHaveLength(1);
    // 明細由後端依剩餘可折讓額組（SP4 Task 13 的 `full: true`）
    expect(bodyOf(calls[0])).toEqual({ reason: "客戶要求取消", full: true });
    expect(header(calls[0], "If-Match-Record")).toBe("4");
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：開立全額折讓單。");
  });

  it("b2b void requires buyer contacted", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({
          kind: "b2b",
          buyer_label: "好朋友公司",
          buyer_tax_id: "12345675",
          carrier: null,
          actions: actions({ void: { allowed: true, mode: "void", explanation: "這張發票會作廢，作廢後不能復原（後端）" } }),
        }),
        [`POST ${API}/invoices/${INV}/void`]: { result: INV },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    await wrapper.get("[data-testid=einv-action-void]").trigger("click");
    await settle();
    const reason = document.querySelector("[data-testid=einv-dialog-reason]") as HTMLTextAreaElement;
    reason.value = "開錯金額";
    reason.dispatchEvent(new Event("input"));
    await settle();
    const submit = document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    // 沒勾「我已聯絡買方」不能送出
    expect(submit.disabled).toBe(true);
    const contacted = document.querySelector("[data-testid=einv-dialog-contacted]") as HTMLInputElement;
    expect(contacted.closest("label")?.textContent).toContain("我已聯絡買方");
    contacted.click();
    await settle();
    expect(submit.disabled).toBe(false);
    submit.click();
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/void`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ reason: "開錯金額", buyer_contacted: true });
    expect(header(calls[0], "If-Match-Record")).toBe("4");
  });

  it("action errors show backend message", async () => {
    stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({ actions: actions({ void: { allowed: true, mode: "void", explanation: "這張發票會作廢（後端）" } }) }),
        [`POST ${API}/invoices/${INV}/void`]: () => new Response(JSON.stringify({ error: { code: "void_not_allowed", message: "已經過了作廢期限（後端）" } }), { status: 409, headers: { "Content-Type": "application/json" } }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    await wrapper.get("[data-testid=einv-action-void]").trigger("click");
    await settle();
    const reason = document.querySelector("[data-testid=einv-dialog-reason]") as HTMLTextAreaElement;
    reason.value = "重複開立";
    reason.dispatchEvent(new Event("input"));
    await settle();
    (document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement).click();
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-error]")?.textContent).toBe("已經過了作廢期限（後端）");
  });

  it("buttons follow backend actions; retry, cancel-reissue and allowance resolve", async () => {
    const AL = "22222222-bbbb-4bbb-8bbb-000000000001";
    const allowance = {
      id: AL,
      allowance_number: "AL-202611-0001",
      provider_allowance_no: null,
      source_kind: "manual",
      issued_at: null,
      period: null,
      tax_type_label: "應稅（後端）",
      amount: 100,
      tax_amount: 5,
      total: 105,
      reason: "瑕疵",
      status: "rejected",
      status_label: "需要處理（後端）",
      last_error: { code: "allowance_unconfirmed", message: "折讓單送出後沒有收到結果，請到綠界廠商後台確認（後端）" },
      row_version: 7,
      actions: { void: false, resolve_issue: true, resolve_void: false },
    };
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({
          kind: "b2b",
          buyer_tax_id: "12345675",
          allowance_total: 105,
          allowances: [allowance],
          actions: actions({ retry: true, cancel_reissue: { allowed: true, explanation: "這張發票會註銷，系統會用更正後的資料重開（後端）" } }),
        }),
        [`POST ${API}/invoices/${INV}/retry`]: { result: INV },
        [`POST ${API}/invoices/${INV}/cancel-reissue`]: { result: INV },
        [`POST ${API}/allowances/${AL}/resolve`]: { result: AL },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    // 只顯示後端允許的按鈕
    expect(wrapper.find("[data-testid=einv-action-void]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=einv-action-allowance]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=einv-action-proof]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=einv-allowed]").text()).toBe("已折讓 105 元");

    await wrapper.get("[data-testid=einv-action-retry]").trigger("click");
    await settle();
    const retry = callsTo(fetchMock, `${API}/invoices/${INV}/retry`);
    expect(retry).toHaveLength(1);
    expect(header(retry[0], "If-Match-Record")).toBe("4");

    // 註銷重開：B2B 要勾「我已聯絡買方」，只送有填的更正欄位
    await wrapper.get("[data-testid=einv-action-cancel]").trigger("click");
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-explanation]")?.textContent).toBe("這張發票會註銷，系統會用更正後的資料重開（後端）");
    const set = (id: string, value: string) => {
      const el = document.querySelector(`[data-testid=${id}]`) as HTMLInputElement;
      el.value = value;
      el.dispatchEvent(new Event("input"));
    };
    set("einv-dialog-reason", "統編填錯");
    set("einv-dialog-tax-id", "04595257");
    await settle();
    const submit = () => document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    expect(submit().disabled).toBe(true);
    (document.querySelector("[data-testid=einv-dialog-contacted]") as HTMLInputElement).click();
    await settle();
    submit().click();
    await settle();
    const cancel = callsTo(fetchMock, `${API}/invoices/${INV}/cancel-reissue`);
    expect(cancel).toHaveLength(1);
    expect(bodyOf(cancel[0])).toEqual({ reason: "統編填錯", corrections: { buyer_tax_id: "04595257" }, buyer_contacted: true });

    // 沒有確定結果的折讓：人工確認
    expect(wrapper.get(`[data-testid=einv-allowance-${AL}]`).text()).toContain("折讓單送出後沒有收到結果，請到綠界廠商後台確認（後端）");
    await wrapper.get(`[data-testid=einv-allowance-resolve-${AL}]`).trigger("click");
    await settle();
    (document.querySelector("[data-testid=einv-outcome-yes]") as HTMLInputElement).click();
    await settle();
    set("einv-provider-no", "2026110500001");
    set("einv-day", "2026-11-05");
    set("einv-dialog-reason", "後台查到已開立");
    await settle();
    submit().click();
    await settle();
    const resolve = callsTo(fetchMock, `${API}/allowances/${AL}/resolve`);
    expect(resolve).toHaveLength(1);
    expect(bodyOf(resolve[0])).toEqual({ outcome: "issued", reason: "後台查到已開立", provider_allowance_no: "2026110500001", issued_on: "2026-11-05" });
    expect(header(resolve[0], "If-Match-Record")).toBe("7");
  });

  it("fix, allowance void and resolve-void send what the backend expects", async () => {
    // T11 的動作（Task 14 修正回合接上 Task 13 契約）：修正只送有填的欄位與消費者選項、作廢折讓單、
    // 確認折讓單作廢與否（兩種結果）、確認折讓單沒有開出；版本都帶各自的 row_version
    const VOIDABLE = "22222222-bbbb-4bbb-8bbb-000000000002";
    const PENDING_VOID = "22222222-bbbb-4bbb-8bbb-000000000003";
    const UNCONFIRMED = "22222222-bbbb-4bbb-8bbb-000000000004";
    const allowance = (id: string, over: Obj): Obj => ({
      id,
      allowance_number: `AL-${id.slice(-4)}`,
      provider_allowance_no: null,
      source_kind: "manual",
      issued_at: "2026-11-06T10:00:00+08:00",
      period: "11512",
      tax_type_label: "應稅（後端）",
      amount: 100,
      tax_amount: 5,
      total: 105,
      reason: "瑕疵",
      status: "issued",
      status_label: "已開立（後端）",
      last_error: null,
      row_version: 3,
      actions: { void: false, resolve_issue: false, resolve_void: false },
      ...over,
    });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({
          status: "rejected",
          status_label: "需要處理（後端）",
          last_error: { code: "carrier_invalid", message: "手機條碼不存在，請和買方確認（後端）" },
          allowance_total: 315,
          allowances: [
            allowance(VOIDABLE, { row_version: 5, actions: { void: true, resolve_issue: false, resolve_void: false } }),
            allowance(PENDING_VOID, {
              status: "void_pending",
              status_label: "作廢處理中（後端）",
              last_error: { code: "allowance_void_unconfirmed", message: "作廢送出後沒有收到結果（後端）" },
              row_version: 8,
              actions: { void: false, resolve_issue: false, resolve_void: true },
            }),
            allowance(UNCONFIRMED, {
              status: "rejected",
              status_label: "需要處理（後端）",
              row_version: 9,
              actions: { void: false, resolve_issue: true, resolve_void: false },
            }),
          ],
          actions: actions({ fix: true }),
        }),
        [`PATCH ${API}/invoices/${INV}`]: { result: INV },
        [`POST ${API}/allowances/${VOIDABLE}/void`]: { result: VOIDABLE },
        [`POST ${API}/allowances/${PENDING_VOID}/resolve-void`]: { result: PENDING_VOID },
        [`POST ${API}/allowances/${UNCONFIRMED}/resolve`]: { result: UNCONFIRMED },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    const set = (id: string, value: string) => {
      const el = document.querySelector(`[data-testid=${id}]`) as HTMLInputElement | HTMLSelectElement;
      el.value = value;
      el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input"));
    };
    const submit = () => document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    const explanation = () => document.querySelector("[data-testid=einv-dialog-explanation]")?.textContent;

    // 修正：說明照登後端的錯誤；不必填原因；只送有填的欄位與載具
    await wrapper.get("[data-testid=einv-action-fix]").trigger("click");
    await settle();
    expect(explanation()).toBe("手機條碼不存在，請和買方確認（後端）");
    expect(document.querySelector("[data-testid=einv-dialog-reason]")).toBeNull();
    set("einv-dialog-email", "buyer@example.com");
    set("einv-dialog-consumer-carrier-type", "3J0002");
    await settle();
    set("einv-dialog-consumer-barcode", "/XYZ9876");
    await settle();
    submit().click();
    await settle();
    const fix = fetchMock.mock.calls.filter((c) => String((c as unknown[])[0]) === `${API}/invoices/${INV}` && (c as [string, RequestInit])[1]?.method === "PATCH");
    expect(fix).toHaveLength(1);
    expect(bodyOf(fix[0] as unknown[])).toEqual({ buyer_email: "buyer@example.com", carrier_type: "3J0002", carrier_id: "/XYZ9876" });
    expect(header(fix[0] as unknown[], "If-Match-Record")).toBe("4");

    // 作廢折讓單：原因必填，帶折讓單自己的版本
    await wrapper.get(`[data-testid=einv-allowance-void-${VOIDABLE}]`).trigger("click");
    await settle();
    expect(explanation()).toBe(`折讓單 AL-${VOIDABLE.slice(-4)} 會作廢，作廢後不能復原。`);
    expect(submit().disabled).toBe(true);
    set("einv-dialog-reason", "折讓開錯");
    await settle();
    submit().click();
    await settle();
    const allowanceVoid = callsTo(fetchMock, `${API}/allowances/${VOIDABLE}/void`);
    expect(allowanceVoid).toHaveLength(1);
    expect(bodyOf(allowanceVoid[0])).toEqual({ reason: "折讓開錯" });
    expect(header(allowanceVoid[0], "If-Match-Record")).toBe("5");

    // 確認折讓單作廢與否：要選結果；「已作廢」要帶作廢日期
    await wrapper.get(`[data-testid=einv-allowance-resolve-void-${PENDING_VOID}]`).trigger("click");
    await settle();
    expect(explanation()).toBe("作廢送出後沒有收到結果（後端）");
    set("einv-dialog-reason", "後台查到已作廢");
    await settle();
    expect(submit().disabled).toBe(true);
    (document.querySelector("[data-testid=einv-outcome-yes]") as HTMLInputElement).click();
    await settle();
    set("einv-day", "2026-11-07");
    await settle();
    submit().click();
    await settle();
    let resolveVoid = callsTo(fetchMock, `${API}/allowances/${PENDING_VOID}/resolve-void`);
    expect(resolveVoid).toHaveLength(1);
    expect(bodyOf(resolveVoid[0])).toEqual({ outcome: "voided", reason: "後台查到已作廢", voided_on: "2026-11-07" });
    expect(header(resolveVoid[0], "If-Match-Record")).toBe("8");

    // 「沒有作廢」不帶日期
    await wrapper.get(`[data-testid=einv-allowance-resolve-void-${PENDING_VOID}]`).trigger("click");
    await settle();
    (document.querySelector("[data-testid=einv-outcome-no]") as HTMLInputElement).click();
    set("einv-dialog-reason", "後台查到沒有作廢");
    await settle();
    expect(document.querySelector("[data-testid=einv-day]")).toBeNull();
    submit().click();
    await settle();
    resolveVoid = callsTo(fetchMock, `${API}/allowances/${PENDING_VOID}/resolve-void`);
    expect(resolveVoid).toHaveLength(2);
    expect(bodyOf(resolveVoid[1])).toEqual({ outcome: "not_voided", reason: "後台查到沒有作廢" });

    // 確認折讓單沒有開出：不帶折讓單號與日期，沒有後端訊息時用預設說明
    await wrapper.get(`[data-testid=einv-allowance-resolve-${UNCONFIRMED}]`).trigger("click");
    await settle();
    expect(explanation()).toBe("這張折讓單送出後沒有確定結果，請到加值中心的廠商後台確認後選擇。");
    (document.querySelector("[data-testid=einv-outcome-no]") as HTMLInputElement).click();
    set("einv-dialog-reason", "後台沒有這張");
    await settle();
    expect(document.querySelector("[data-testid=einv-provider-no]")).toBeNull();
    submit().click();
    await settle();
    const resolve = callsTo(fetchMock, `${API}/allowances/${UNCONFIRMED}/resolve`);
    expect(resolve).toHaveLength(1);
    expect(bodyOf(resolve[0])).toEqual({ outcome: "not_issued", reason: "後台沒有這張" });
    expect(header(resolve[0], "If-Match-Record")).toBe("9");
  });

  it("voiding an auto-issued allowance shows the backend warning and needs acknowledgement", async () => {
    const AUTO = "22222222-bbbb-4bbb-8bbb-000000000020";
    const MANUAL = "22222222-bbbb-4bbb-8bbb-000000000021";
    const allowance = (id: string, over: Obj): Obj => ({ id, allowance_number: `AL-${id.slice(-4)}`, provider_allowance_no: null, source_kind: "sales_return", issued_at: "2026-11-06T10:00:00+08:00", period: "11512", tax_type_label: "應稅（後端）", amount: 100, tax_amount: 5, total: 105, reason: "退回", status: "issued", status_label: "已開立（後端）", last_error: null, row_version: 4, actions: { void: true, resolve_issue: false, resolve_void: false }, ...over });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({ allowance_total: 210, allowances: [allowance(AUTO, { void_warning: "庫存與銷貨不會自動調整（後端）" }), allowance(MANUAL, { source_kind: "manual", void_warning: null })] }),
        [`POST ${API}/allowances/${AUTO}/void`]: { result: AUTO },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    const submit = () => document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    const reason = () => document.querySelector("[data-testid=einv-dialog-reason]") as HTMLTextAreaElement;

    // 手動開的折讓：沒有提醒與勾選
    await wrapper.get(`[data-testid=einv-allowance-void-${MANUAL}]`).trigger("click");
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-void-warning]")).toBeNull();
    expect(document.querySelector("[data-testid=einv-dialog-void-ack]")).toBeNull();
    Array.from(document.querySelectorAll("button")).find((x) => x.textContent?.trim() === "取消")!.click();
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog]")).toBeNull();

    // 自動開的折讓：提醒照登，沒勾「我了解」不能送出
    await wrapper.get(`[data-testid=einv-allowance-void-${AUTO}]`).trigger("click");
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-void-warning]")?.textContent).toBe("庫存與銷貨不會自動調整（後端）");
    reason().value = "折讓開錯";
    reason().dispatchEvent(new Event("input"));
    await settle();
    expect(submit().disabled).toBe(true);
    const ack = document.querySelector("[data-testid=einv-dialog-void-ack]") as HTMLInputElement;
    ack.checked = true;
    ack.dispatchEvent(new Event("change"));
    await settle();
    expect(submit().disabled).toBe(false);
    submit().click();
    await settle();
    const calls = callsTo(fetchMock, `${API}/allowances/${AUTO}/void`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ reason: "折讓開錯", acknowledge_warning: true });
    expect(header(calls[0], "If-Match-Record")).toBe("4");
  });

  it("shipment page shows invoice panel and platform label", async () => {
    const bySource = (kind: string, id: string) => `${API}/by-source?source_kind=${kind}&source_id=${id}`;
    const fetchMock = stubApi(
      einvBase({
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", { status: "posted", invoice_by: "merchant", order_id: null }),
        [bySource("shipment", "s1")]: { items: [{ invoice_id: INV, number: "AB12345678", status: "issued", status_label: "已開立", issued_on: "2026-11-05" }] },
        "/api/v1/sales/shipments/s2": docOut("sal_shipment", "s2", { status: "posted", invoice_by: "platform_periodic", order_id: "o2", channel_account_id: "ch1", order_date: "2026-11-04", doc_date: "2026-11-06" }),
        [bySource("shipment", "s2")]: { items: [] },
        "/api/v1/sales/sales-orders/o2": docOut("sal_order", "o2", { status: "confirmed", invoice_by: "platform_periodic", channel_account_id: "ch1", channel_order_no: "M123", doc_date: "2026-11-05" }),
        [bySource("sales_order", "o2")]: { items: [] },
        [`${API}/responsibility?channel_account_id=ch1&at=2026-11-05`]: { responsibility: "platform_periodic", responsibility_label: "平台開給消費者（後端）", issuer_label: "由momo開立，不需要你開" },
        [`${API}/responsibility?channel_account_id=ch1&at=2026-11-04`]: { responsibility: "platform_periodic", responsibility_label: "平台開給消費者（後端）", issuer_label: "由momo開立，不需要你開（出貨單）" },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/shipments/s1");
    const panel = wrapper.get("[data-testid=invoice-panel]");
    expect(panel.get("[data-testid=invoice-panel-number]").text()).toBe("AB12345678");
    expect(panel.get("[data-testid=invoice-panel-number]").attributes("href")).toContain(`/erp/einvoice/invoices/${INV}`);
    expect(panel.get("[data-testid=invoice-panel-status]").text()).toBe("已開立");

    // momo 訂單：沒有發票，顯示由誰開立
    await router.push("/erp/sales/orders/o2");
    await settle();
    expect(wrapper.get("[data-testid=invoice-panel-issuer]").text()).toBe("由momo開立，不需要你開");

    // momo 訂單的出貨單：通路帳號與訂單日期由出貨單自己帶（SP4 Task 13），不再多讀一次訂單
    const orderReads = callsTo(fetchMock, "/api/v1/sales/sales-orders/o2", "GET").length;
    await router.push("/erp/sales/shipments/s2");
    await settle();
    expect(wrapper.get("[data-testid=invoice-panel-issuer]").text()).toBe("由momo開立，不需要你開（出貨單）");
    expect(callsTo(fetchMock, "/api/v1/sales/sales-orders/o2", "GET")).toHaveLength(orderReads);
  });

  it("automatic void warning and source come from backend", async () => {
    stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({
          kind: "b2b",
          buyer_tax_id: "12345675",
          status: "voided",
          status_label: "已作廢（後端）",
          warnings: [{ code: "b2b_contact_buyer", label: "這張有統編的發票因銷貨退回自動作廢，請聯絡買方（後端）" }],
          voids: [{ id: "v1", kind: "void", kind_label: "作廢（後端）", source: "return", source_label: "銷貨退回自動作廢（後端）", reason: "整筆退貨", status: "done", status_label: "已完成（後端）", done_at: "2026-11-06T10:00:00+08:00", last_error: null }],
        }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    expect(wrapper.get("[data-testid=einv-warnings]").text()).toBe("這張有統編的發票因銷貨退回自動作廢，請聯絡買方（後端）");
    expect(wrapper.get("[data-testid=einv-void-source]").text()).toBe("銷貨退回自動作廢（後端）");
    // 前端不再依狀態自己加提醒
    expect(wrapper.find("[data-testid=einv-b2b-contact]").exists()).toBe(false);
    // 有統編的品項金額是未稅
    expect(wrapper.get("[data-testid=einv-lines-amount-head]").text()).toBe("金額（元，未稅）");
  });

  it("allowance amounts are whole yuan and line column says tax included", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({ actions: actions({ allowance: { allowed: true, remaining: 1050 } }) }),
        [`POST ${API}/invoices/${INV}/allowances`]: { result: "al1" },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    expect(wrapper.get("[data-testid=einv-lines-amount-head]").text()).toBe("金額（元，含稅）");
    await wrapper.get("[data-testid=einv-action-allowance]").trigger("click");
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-explanation]")?.textContent).toContain("這張發票還能折讓 1,050 元（含稅）");
    const set = (id: string, value: string) => {
      const el = document.querySelector(`[data-testid=${id}]`) as HTMLInputElement;
      el.value = value;
      el.dispatchEvent(new Event("input"));
    };
    set("einv-dialog-reason", "瑕疵");
    set("einv-allowance-amount-0", "10.5");
    await settle();
    const submit = document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement;
    submit.click();
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-error]")?.textContent).toBe("第 1 列的金額請填大於 0 的整數元。");
    expect(callsTo(fetchMock, `${API}/invoices/${INV}/allowances`)).toHaveLength(0);
    set("einv-allowance-amount-0", "100");
    await settle();
    submit.click();
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/allowances`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ reason: "瑕疵", lines: [{ description: "綠茶", qty: "1", unit_price_minor: 10000, tax_type: "1" }] });
  });

  it("proof download ignores a second click while downloading", async () => {
    // 換成子類別而不是改真的 URL：unstubAllGlobals 後全域的 URL 原封不動，不會漏到後面的測試
    class FakeURL extends URL {
      static createObjectURL = vi.fn(() => "blob:proof");
      static revokeObjectURL = vi.fn();
    }
    const realURL = URL;
    vi.stubGlobal("URL", FakeURL);
    // 下載完 1 秒後才釋放物件網址：計時器在這個測試裡跑完，不留到換回真的 URL 之後
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    let release = () => {};
    const gate = hold(new Promise<void>((r) => (release = r)));
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: detail({ kind: "b2b", buyer_tax_id: "12345675", actions: actions({ proof_pdf: true }) }),
        [`${API}/invoices/${INV}/proof.pdf`]: async () => {
          await gate;
          return new Response(new Blob(["%PDF-1.4"]), { status: 200, headers: { "Content-Type": "application/pdf" } });
        },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    const button = wrapper.get("[data-testid=einv-action-proof]");
    await button.trigger("click");
    await settle();
    expect((button.element as HTMLButtonElement).disabled).toBe(true);
    await button.trigger("click");
    release();
    await settle();
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/invoices/${INV}/proof.pdf`)).toHaveLength(1);
    expect((button.element as HTMLButtonElement).disabled).toBe(false);
    expect(FakeURL.createObjectURL).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(REVOKE_DELAY_MS);
    expect(FakeURL.revokeObjectURL).toHaveBeenCalledWith("blob:proof");
    vi.useRealTimers();
    vi.unstubAllGlobals();
    expect(URL).toBe(realURL);
    expect((realURL as unknown as { createObjectURL?: unknown }).createObjectURL).not.toBe(FakeURL.createObjectURL);
  });

  it("attention count shows before opening the tab", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices`]: { items: [listItem()], next_cursor: null },
        [`${API}/summary`]: { status: "live", attention_count: 3, held_count: 0, current_period: "11512" },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices");
    expect(wrapper.get("[data-testid=einv-tab-attention]").text()).toBe("需要處理（3）");
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/attention`)).toBe(false);
  });

  it("search keeps applied text for more and resets the cursor", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices`]: { items: [listItem()], next_cursor: "c1" },
        [`${API}/invoices?cursor=c1`]: { items: [listItem({ id: "x2", number: "ZZ00000002" })], next_cursor: null },
        [`${API}/invoices?q=ZZ9`]: { items: [], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices");
    // 改了搜尋字但還沒按查詢：載入更多仍用原本的條件
    await wrapper.get("[data-testid=einv-q]").setValue("ZZ9");
    await wrapper.get("[data-testid=einv-more]").trigger("click");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices?q=ZZ9&cursor=c1`)).toBe(false);
    expect(wrapper.findAll("[data-testid=einv-row]")).toHaveLength(2);
    // 按查詢：從第一頁重新讀，沒有結果時說找不到
    await wrapper.get("form[role=search]").trigger("submit");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices?q=ZZ9`)).toBe(true);
    expect(wrapper.get("[data-testid=einv-empty]").text()).toBe("找不到符合的發票。");
    expect(wrapper.find("[data-testid=einv-more]").exists()).toBe(false);
  });

  it("current period from the url is not listed twice", async () => {
    const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "numeric" }).formatToParts(new Date());
    const month = Number(parts.find((p) => p.type === "month")?.value);
    const current = `${Number(parts.find((p) => p.type === "year")?.value) - 1911}${String(month % 2 ? month + 1 : month).padStart(2, "0")}`;
    const fetchMock = stubApi(einvBase({ [`${API}/invoices`]: { items: [], next_cursor: null } }));
    const { wrapper } = await mountApp(`/erp/einvoice/invoices?period=${current}`);
    const select = wrapper.get("[data-testid=einv-period]").element as HTMLSelectElement;
    expect(select.value).toBe("");
    expect([...select.options].filter((o) => o.value === current)).toHaveLength(0);
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices`)).toBe(true);
  });

  it("vat period link lists invoices of that vat period", async () => {
    const fetchMock = stubApi(einvBase({ [`${API}/invoices?vat_period=11511`]: { items: [listItem()], next_cursor: null } }));
    const { wrapper } = await mountApp("/erp/einvoice/invoices?vat_period=11511");
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices?vat_period=11511`)).toBe(true);
    expect(wrapper.find("[data-testid=einv-period]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=einv-vat-period]").find("a").attributes("href")).toContain("/erp/accounting/vat/11511");
    expect(wrapper.findAll("[data-testid=einv-row]")).toHaveLength(1);
    // 改看發票期別：回到本期
    await wrapper.get("[data-testid=einv-vat-leave]").trigger("click");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${API}/invoices`)).toBe(true);
    expect(wrapper.find("[data-testid=einv-period]").exists()).toBe(true);
  });

  it("attention rebuild draft and new codes render backend text", async () => {
    const item = (over: Obj) => ({ invoice_id: INV, allowance_id: null, number: "ZZ00000009", source_doc_no: "SET-202611-0001", next_step: null, deadline_at: null, request_id: null, actions: {}, ...over });
    let rebuilt = false;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/attention`]: () =>
          new Response(
            JSON.stringify({
              items: rebuilt
                ? [item({ code: "reconcile_stale", title: "每日比對已經兩天沒有完成（後端）", next_step: "請確認加值中心連線（後端）" })]
                : [
                    item({ code: "platform_voided", title: "momo 的彙總發票已作廢，這個月要重新開立（後端）", next_step: "按「重建彙總發票草稿」（後端）", request_id: 42, actions: { rebuild_draft: true } }),
                    item({ code: "reconcile_failed", title: "加值中心顯示字軌 AB 已用 120 張，系統只有 118 張（後端）", next_step: "請聯絡綠界客服（後端）" }),
                  ],
              count: rebuilt ? 1 : 2,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        [`POST ${API}/platform-requests/42/rebuild-draft`]: () => {
          rebuilt = true;
          return new Response(JSON.stringify({ result: "inv-new" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    expect(wrapper.get("[data-testid=einv-attention-reconcile_failed]").get("[data-testid=einv-attention-title]").text()).toBe("加值中心顯示字軌 AB 已用 120 張，系統只有 118 張（後端）");
    expect(wrapper.get("[data-testid=einv-attention-reconcile_failed]").find("[data-testid=einv-attention-rebuild]").exists()).toBe(false);
    await wrapper.get("[data-testid=einv-attention-platform_voided]").get("[data-testid=einv-attention-rebuild]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/platform-requests/42/rebuild-draft`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({});
    expect(header(calls[0], "If-Match-Record")).toBeNull();
    expect(wrapper.get("[data-testid=einv-attention-notice]").text()).toContain("已重建彙總發票草稿");
    expect(wrapper.get("[data-testid=einv-attention-reconcile_stale]").text()).toContain("每日比對已經兩天沒有完成（後端）");
  });

  it("attention rebuild error shown verbatim", async () => {
    stubApi(
      einvBase({
        [`${API}/attention`]: { items: [{ code: "settlement_unapplied", invoice_id: null, allowance_id: null, number: null, source_doc_no: "SET-1", title: "撥款資料更新了（後端）", next_step: null, deadline_at: null, request_id: 7, actions: { rebuild_draft: true } }], count: 1 },
        [`POST ${API}/platform-requests/7/rebuild-draft`]: () => new Response(JSON.stringify({ error: { code: "draft_up_to_date", message: "草稿已經是最新的撥款資料（後端）" } }), { status: 409, headers: { "Content-Type": "application/json" } }),
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    await wrapper.get("[data-testid=einv-attention-rebuild]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=einv-attention-error-item]").text()).toBe("草稿已經是最新的撥款資料（後端）");
  });

  it("nav link without period drops a stale vat period or period; choosing a period writes the url", async () => {
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices`]: { items: [listItem()], next_cursor: null },
        [`${API}/invoices?vat_period=11511`]: { items: [listItem()], next_cursor: null },
        [`${API}/invoices?period=11510`]: { items: [listItem()], next_cursor: null },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/einvoice/invoices?vat_period=11511");
    expect(wrapper.find("[data-testid=einv-vat-period]").exists()).toBe(true);
    // 從選單點「發票」：網址沒有期別，清單回到本期
    await router.push("/erp/einvoice/invoices");
    await settle();
    expect(wrapper.find("[data-testid=einv-vat-period]").exists()).toBe(false);
    expect(fetchMock.mock.calls.at(-1)?.[0]).toBe(`${API}/invoices`);
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/invoices`)).toHaveLength(1);

    // ?period= 也一樣：換到別期再點選單，下拉回到本期
    await router.push("/erp/einvoice/invoices?period=11510");
    await settle();
    expect((wrapper.get("[data-testid=einv-period]").element as HTMLSelectElement).value).toBe("11510");
    await router.push("/erp/einvoice/invoices");
    await settle();
    expect((wrapper.get("[data-testid=einv-period]").element as HTMLSelectElement).value).toBe("");
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/invoices`)).toHaveLength(2);

    // 選期別：寫回網址（上一頁、分享連結留得住），只讀一次
    await wrapper.get("[data-testid=einv-period]").setValue("11510");
    await settle();
    expect(router.currentRoute.value.query.period).toBe("11510");
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/invoices?period=11510`)).toHaveLength(2);
  });

  it("list and detail use the same taipei date-time format", async () => {
    stubApi(
      einvBase({
        [`${API}/invoices`]: { items: [listItem({ issued_at: "2026-11-05T18:30:00Z" })], next_cursor: null },
        [`${API}/invoices/${INV}`]: detail({ issued_at: "2026-11-05T18:30:00Z" }),
      }),
    );
    const list = await mountApp("/erp/einvoice/invoices");
    // 臺灣時間已經是 11 月 6 日
    expect(list.wrapper.get("[data-testid=einv-row]").find("td[data-label=開立日期]").text()).toBe("2026-11-06");
    list.wrapper.unmount();
    document.body.innerHTML = "";
    const page = await mountApp(`/erp/einvoice/invoices/${INV}`);
    expect(page.wrapper.get(".einv-dl").text()).toContain("2026-11-06 02:30");
  });

  it("issue draft dialog sends prefilled and filled fields only", async () => {
    let version = 4;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: () =>
          new Response(JSON.stringify(detail({ kind: "b2b", status: "draft", number: null, buyer_tax_id: "12345675", buyer_name: "好朋友公司", remark: "11 月彙總", row_version: version, actions: actions({ issue_draft: version === 4 }) })), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`POST ${API}/invoices/${INV}/issue-draft`]: () => {
          version = 5;
          return new Response(JSON.stringify({ result: INV }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    await wrapper.get("[data-testid=einv-action-issue-draft]").trigger("click");
    await settle();
    const input = (id: string) => document.querySelector(`[data-testid=${id}]`) as HTMLInputElement;
    // 預填後端的買方資料與備註；不用填原因
    expect(input("einv-dialog-tax-id").value).toBe("12345675");
    expect(input("einv-dialog-name").value).toBe("好朋友公司");
    expect(input("einv-dialog-remark").value).toBe("11 月彙總");
    expect(document.querySelector("[data-testid=einv-dialog-reason]")).toBeNull();
    expect(document.querySelector("[data-testid=einv-dialog-consumer]")).toBeNull();
    // 清空備註、補上地址：空白的欄位不送
    input("einv-dialog-remark").value = "  ";
    input("einv-dialog-remark").dispatchEvent(new Event("input"));
    input("einv-dialog-address").value = " 臺北市信義區 ";
    input("einv-dialog-address").dispatchEvent(new Event("input"));
    await settle();
    (document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement).click();
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/issue-draft`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ buyer_tax_id: "12345675", buyer_name: "好朋友公司", buyer_address: "臺北市信義區" });
    expect(header(calls[0], "If-Match-Record")).toBe("4");
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：確認開立。");
    // 重新讀取後照新的 actions，按鈕不見了
    expect(callsTo(fetchMock, `${API}/invoices/${INV}`, "GET")).toHaveLength(2);
    expect(wrapper.find("[data-testid=einv-action-issue-draft]").exists()).toBe(false);
  });

  it("refresh draft posts with the record version and reloads", async () => {
    let refreshed = false;
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: () =>
          new Response(JSON.stringify(detail({ status: "draft", number: null, total_amount: refreshed ? 1200 : 1050, actions: actions({ refresh_draft: !refreshed }) })), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`POST ${API}/invoices/${INV}/refresh-draft`]: () => {
          refreshed = true;
          return new Response(JSON.stringify({ result: INV }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    await wrapper.get("[data-testid=einv-action-refresh-draft]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/refresh-draft`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({});
    expect(header(calls[0], "If-Match-Record")).toBe("4");
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：依最新撥款資料更新。");
    expect(wrapper.get(".einv-dl").text()).toContain("1,200");
    expect(wrapper.find("[data-testid=einv-action-refresh-draft]").exists()).toBe(false);
  });

  it("stale 409 reloads the detail so the next try uses the new version", async () => {
    let version = 4;
    /** 別人剛改過：版本號往前一號，回 409。 */
    const stale = () => {
      version += 1;
      return new Response(JSON.stringify({ error: { code: "record_stale", message: "這張發票剛被改過，請重新整理後再改（後端）" } }), { status: 409, headers: { "Content-Type": "application/json" } });
    };
    const ok = () => new Response(JSON.stringify({ result: INV }), { status: 200, headers: { "Content-Type": "application/json" } });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: () => new Response(JSON.stringify(detail({ row_version: version, actions: actions({ retry: true, fix: true }) })), { status: 200, headers: { "Content-Type": "application/json" } }),
        [`POST ${API}/invoices/${INV}/retry`]: (_url: string, init: RequestInit) => (new Headers(init.headers).get("If-Match-Record") === "4" ? stale() : ok()),
        [`PATCH ${API}/invoices/${INV}`]: (_url: string, init: RequestInit) => (new Headers(init.headers).get("If-Match-Record") === "5" ? stale() : ok()),
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    // 直接送出的動作：409 後重新讀取，錯誤留著，再按一次用新的版本號
    await wrapper.get("[data-testid=einv-action-retry]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=einv-error]").text()).toBe("這張發票剛被改過，請重新整理後再改（後端）");
    expect(callsTo(fetchMock, `${API}/invoices/${INV}`, "GET")).toHaveLength(2);
    await wrapper.get("[data-testid=einv-action-retry]").trigger("click");
    await settle();
    const retry = callsTo(fetchMock, `${API}/invoices/${INV}/retry`);
    expect(retry.map((c) => header(c, "If-Match-Record"))).toEqual(["4", "5"]);
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：重試。");

    // 對話框：409 後頁面重新讀取，對話框與錯誤訊息留著，再送一次用新的版本號
    await wrapper.get("[data-testid=einv-action-fix]").trigger("click");
    await settle();
    const gets = callsTo(fetchMock, `${API}/invoices/${INV}`, "GET").length;
    (document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement).click();
    await settle();
    expect(document.querySelector("[data-testid=einv-dialog-error]")?.textContent).toBe("這張發票剛被改過，請重新整理後再改（後端）");
    expect(callsTo(fetchMock, `${API}/invoices/${INV}`, "GET")).toHaveLength(gets + 1);
    (document.querySelector("[data-testid=einv-dialog-submit]") as HTMLButtonElement).click();
    await settle();
    const fixes = callsTo(fetchMock, `${API}/invoices/${INV}`, "PATCH");
    expect(fixes.map((c) => header(c, "If-Match-Record"))).toEqual(["5", "6"]);
    expect(document.querySelector("[data-testid=einv-dialog]")).toBeNull();
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：修正發票。");
  });

  it("detail dialog loads options only when a dialog needs carrier types", async () => {
    const fetchMock = stubApi(einvBase({ [`${API}/invoices/${INV}`]: detail({ actions: actions({ fix: true, void: { allowed: true, mode: "void", explanation: "作廢（後端）" } }) }) }));
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    const optionCalls = () => fetchMock.mock.calls.filter((c) => c[0] === "/api/v1/erp/options").length;
    expect(optionCalls()).toBe(0);
    await wrapper.get("[data-testid=einv-action-void]").trigger("click");
    await settle();
    expect(optionCalls()).toBe(0);
    await wrapper.get("[data-testid=einv-action-fix]").trigger("click");
    await settle();
    expect(optionCalls()).toBe(1);
  });

  it("retry void on the invoice and on an allowance follows backend actions; 409 shown verbatim and reloads", async () => {
    const AL = "22222222-bbbb-4bbb-8bbb-000000000009";
    let stuck = true;
    const allowance = {
      id: AL,
      allowance_number: "AL-202611-0009",
      provider_allowance_no: null,
      source_kind: "manual",
      issued_at: "2026-11-05T10:00:00+08:00",
      period: "11512",
      tax_type_label: "應稅（後端）",
      amount: 100,
      tax_amount: 5,
      total: 105,
      reason: "瑕疵",
      status: "void_pending",
      status_label: "作廢中（後端）",
      last_error: null,
      row_version: 7,
      actions: { void: false, resolve_issue: false, resolve_void: false, retry_void: true },
    };
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/invoices/${INV}`]: () => json(detail({ status: "voiding", status_label: "作廢中（後端）", allowances: [allowance], actions: actions({ retry_void: stuck }) })),
        [`POST ${API}/invoices/${INV}/retry-void`]: () => {
          stuck = false;
          return json({ result: INV });
        },
        [`POST ${API}/allowances/${AL}/retry-void`]: () => json({ error: { code: "allowance_status", message: "這張折讓單的作廢沒有卡住（後端）" } }, 409),
      }),
    );
    const { wrapper } = await mountApp(`/erp/einvoice/invoices/${INV}`);
    await wrapper.get("[data-testid=einv-action-retry-void]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/retry-void`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({});
    expect(header(calls[0], "If-Match-Record")).toBe("4");
    expect(wrapper.get("[data-testid=einv-notice]").text()).toBe("已送出：重新送出作廢。");
    // 重新讀取後照新的 actions，按鈕不見了
    expect(wrapper.find("[data-testid=einv-action-retry-void]").exists()).toBe(false);

    const gets = callsTo(fetchMock, `${API}/invoices/${INV}`, "GET").length;
    await wrapper.get(`[data-testid=einv-allowance-retry-void-${AL}]`).trigger("click");
    await settle();
    const al = callsTo(fetchMock, `${API}/allowances/${AL}/retry-void`);
    expect(al).toHaveLength(1);
    expect(bodyOf(al[0])).toEqual({});
    expect(header(al[0], "If-Match-Record")).toBe("7");
    expect(wrapper.get("[data-testid=einv-error]").text()).toBe("這張折讓單的作廢沒有卡住（後端）");
    expect(callsTo(fetchMock, `${API}/invoices/${INV}`, "GET")).toHaveLength(gets + 1);
  });

  it("attention retry void buttons follow actions and read the version from the detail", async () => {
    const AL = "22222222-bbbb-4bbb-8bbb-000000000010";
    const item = (code: string, over: Obj) => ({ code, invoice_id: INV, allowance_id: null, number: "ZZ00000001", source_doc_no: null, title: `${code} 的原因（後端）`, next_step: `${code} 的下一步（後端）`, deadline_at: null, request_id: null, actions: {}, ...over });
    let open = true;
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/attention`]: () =>
          json({
            items: open
              ? [
                  item("void_rejected", {}),
                  item("void_stuck", { actions: { retry_void: true } }),
                  item("allowance_void_stuck", { allowance_id: AL, actions: { retry_allowance_void: true } }),
                ]
              : [],
            count: open ? 3 : 0,
          }),
        [`${API}/invoices/${INV}`]: detail({ row_version: 8, allowances: [{ id: AL, allowance_number: "AL-1", row_version: 3, actions: { void: false, resolve_issue: false, resolve_void: false, retry_void: true } }] }),
        [`POST ${API}/invoices/${INV}/retry-void`]: () => json({ error: { code: "void_status", message: "這張發票的作廢沒有卡住（後端）" } }, 409),
        [`POST ${API}/allowances/${AL}/retry-void`]: () => {
          open = false;
          return json({ result: AL });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    // 原因與下一步照登；按鈕只看 actions
    const rejected = wrapper.get("[data-testid=einv-attention-void_rejected]");
    expect(rejected.get("[data-testid=einv-attention-title]").text()).toBe("void_rejected 的原因（後端）");
    expect(rejected.get("[data-testid=einv-attention-next]").text()).toBe("void_rejected 的下一步（後端）");
    expect(rejected.find("button").exists()).toBe(false);
    const stuck = wrapper.get("[data-testid=einv-attention-void_stuck]");
    expect(stuck.get("[data-testid=einv-attention-title]").text()).toBe("void_stuck 的原因（後端）");
    expect(stuck.find("[data-testid=einv-attention-retry-allowance-void]").exists()).toBe(false);

    // 發票：版本號從明細讀，409 照登並重新讀取清單
    const lists = fetchMock.mock.calls.filter((c) => c[0] === `${API}/attention`).length;
    await stuck.get("[data-testid=einv-attention-retry-void]").trigger("click");
    await settle();
    const inv = callsTo(fetchMock, `${API}/invoices/${INV}/retry-void`);
    expect(inv).toHaveLength(1);
    expect(bodyOf(inv[0])).toEqual({});
    expect(header(inv[0], "If-Match-Record")).toBe("8");
    expect(wrapper.get("[data-testid=einv-attention-void_stuck]").get("[data-testid=einv-attention-error-item]").text()).toBe("這張發票的作廢沒有卡住（後端）");
    expect(fetchMock.mock.calls.filter((c) => c[0] === `${API}/attention`)).toHaveLength(lists + 1);

    // 折讓單：用折讓單自己的版本號
    const allowanceItem = wrapper.get("[data-testid=einv-attention-allowance_void_stuck]");
    expect(allowanceItem.find("[data-testid=einv-attention-retry-void]").exists()).toBe(false);
    await allowanceItem.get("[data-testid=einv-attention-retry-allowance-void]").trigger("click");
    await settle();
    const al = callsTo(fetchMock, `${API}/allowances/${AL}/retry-void`);
    expect(al).toHaveLength(1);
    expect(header(al[0], "If-Match-Record")).toBe("3");
    expect(wrapper.get("[data-testid=einv-attention-notice]").text()).toBe("已重新送出作廢。");
    expect(wrapper.find("[data-testid=einv-attention-allowance_void_stuck]").exists()).toBe(false);
  });

  it("attention retry issue button follows actions and sends retry with the detail version", async () => {
    const item = (code: string, over: Obj) => ({ code, invoice_id: INV, allowance_id: null, number: null, source_doc_no: "SH-1", title: `${code} 的原因（後端）`, next_step: `${code} 的下一步（後端）`, deadline_at: null, request_id: null, actions: {}, ...over });
    let open = true;
    const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    const fetchMock = stubApi(
      einvBase({
        [`${API}/attention`]: () => json({ items: open ? [item("send_failed", { actions: { retry_issue: true } }), item("deadline_near", { actions: {} })] : [], count: open ? 1 : 0 }),
        [`${API}/invoices/${INV}`]: detail({ row_version: 5 }),
        [`POST ${API}/invoices/${INV}/retry`]: () => {
          open = false;
          return json({ result: INV });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    const failed = wrapper.get("[data-testid=einv-attention-send_failed]");
    expect(failed.get("[data-testid=einv-attention-title]").text()).toBe("send_failed 的原因（後端）");
    expect(wrapper.get("[data-testid=einv-attention-deadline_near]").find("button").exists()).toBe(false);
    await failed.get("[data-testid=einv-attention-retry-issue]").trigger("click");
    await settle();
    const calls = callsTo(fetchMock, `${API}/invoices/${INV}/retry`);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({});
    expect(header(calls[0], "If-Match-Record")).toBe("5");
    expect(wrapper.get("[data-testid=einv-attention-notice]").text()).toBe("已重新送出發票。");
    expect(wrapper.find("[data-testid=einv-attention-send_failed]").exists()).toBe(false);
  });

  it("attention retry issue button hidden when the role cannot retry", async () => {
    stubApi(einvBase({ [`${API}/attention`]: { items: [{ code: "send_failed", invoice_id: INV, allowance_id: null, number: null, source_doc_no: "SH-1", title: "送出失敗（後端）", next_step: "下一步（後端）", deadline_at: null, request_id: null, actions: { retry_issue: false } }], count: 1 } }));
    const { wrapper } = await mountApp("/erp/einvoice/invoices?tab=attention");
    expect(wrapper.get("[data-testid=einv-attention-send_failed]").find("button").exists()).toBe(false);
  });

  it("invoice panel hidden without einvoice module", async () => {
    const fetchMock = stubApi(
      einvBase({
        "/api/v1/workspace/view": { ...(einvBase()["/api/v1/workspace/view"] as Obj), modules: ["crm", "inventory", "purchasing", "sales"] },
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", { status: "posted", invoice_by: "merchant" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/s1");
    expect(wrapper.find("[data-testid=invoice-panel]").exists()).toBe(false);
    expect(fetchMock.mock.calls.some((c) => String(c[0]).startsWith(`${API}/`))).toBe(false);
  });
});
