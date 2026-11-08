import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { health, json, retailBase } from "./erpRetailHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const OPEN = [
  { yyyymm: "202610", status: "closed", closed_at: "2026-11-01T01:00:00Z", closed_by: "會計" },
  { yyyymm: "202611", status: "open", closed_at: null, closed_by: null },
];
const P = "/api/v1/costing/periods";
const CLEAN = { drafts: [], negative: [], preconditions: [] };

function page(over: Record<string, unknown> = {}, modules?: string[]) {
  return retailBase({ [P]: OPEN, ...over }, modules);
}

describe("cost close wizard", () => {
  it("wizard blocks on negative stock and links to fix", async () => {
    stubApi(page({ [`${P}/202611/checks`]: { drafts: [], negative: [{ item_id: "i2", item_name: "紅茶", warehouse_name: "中山店", on_hand: "-2" }], preconditions: [] } }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=check-negative]").text()).toContain("紅茶");
    expect(wrapper.get("[data-testid=negative-fix-link]").attributes("href")).toBe("/erp/inventory/ledger?item_id=i2");
    expect((wrapper.get("[data-testid=cost-next]").element as HTMLButtonElement).disabled).toBe(true);
    expect(wrapper.get("[data-testid=step-why]").text()).toContain("為什麼");
  });

  it("preconditions are listed and block", async () => {
    stubApi(page({ [`${P}/202611/checks`]: { drafts: [], negative: [], preconditions: [{ code: "prior_month_open", message: "上個月份尚未結算" }] } }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=check-preconditions]").text()).toContain("上個月份尚未結算");
    expect(wrapper.find("[data-testid=precondition-link]").exists()).toBe(true);
    expect((wrapper.get("[data-testid=cost-next]").element as HTMLButtonElement).disabled).toBe(true);
  });

  it("drafts require acknowledgement", async () => {
    const fetchMock = stubApi(
      page({
        [`${P}/202611/checks`]: { drafts: [{ doc_kind: "inv_transfer", label: "調撥", count: 2 }, { doc_kind: "sal_order", label: "訂單", count: 1 }], negative: [], preconditions: [] },
        [`${P}/202611/preview`]: { items: [] },
        [`POST ${P}/202611/close`]: { result: "202611" },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=check-drafts]").text()).toContain("3 張草稿");
    expect(wrapper.get("[data-testid=draft-fix-link]").attributes("href")).toBe("/erp/inventory/transfers");
    const next = () => wrapper.get("[data-testid=cost-next]").element as HTMLButtonElement;
    expect(next().disabled).toBe(true);
    await wrapper.get("[data-testid=ack-drafts]").setValue(true);
    expect(next().disabled).toBe(false);
    await next().click();
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-confirm]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/202611/close`)[0])).toEqual({ acknowledge_drafts: true });
    expect(wrapper.get("[data-testid=cost-done]").text()).toContain("11 月的成本已經結算");
  });

  it("labor step only with manufacturing module", async () => {
    // 第 2 步依後端檢查結果的 `manufacturing.enabled` 出現（細節見 erpCostingMfg.spec.ts）
    const mfg = { enabled: true, conversion_defaults: null, wip_open: [], subcontract_fee_missing: [] };
    stubApi(page({ [`${P}/202611/checks`]: { ...CLEAN, manufacturing: mfg } }, ["crm", "inventory", "purchasing", "sales", "retail", "manufacturing"]));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=conversion-step]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=step-why]").text()).toContain("工費");
  });

  it("no manufacturing goes straight to preview", async () => {
    stubApi(page({ [`${P}/202611/checks`]: CLEAN, [`${P}/202611/preview`]: { items: [] } }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=conversion-step]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=step-why]").text()).toContain("試算");
  });

  it("preview drilldown", async () => {
    stubApi(
      page({
        [`${P}/202611/checks`]: CLEAN,
        [`${P}/202611/preview`]: { items: [{ item_id: "i1", code: "P000001", name: "茉莉綠茶", open_qty: "0", open_value: 0, in_valued_qty: "15", in_valued_value: 16500, avg_unit_cost: "1100", out_qty: "4", out_value: 4400, end_qty: "11", end_value: 12100, warning: null }] },
        [`${P}/202611/items/i1`]: { moves: [{ doc_kind: "pur_receipt", doc_id: "r1", doc_no: "PR-202611-0001", doc_date: "2026-11-02", move_kind: "receipt", qty: "10", value_minor: 10000 }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    const row = wrapper.get("[data-testid=preview-row-i1]").text();
    expect(row).toContain("NT$ 11.00");
    expect(row).toContain("NT$ 121.00");
    await wrapper.get("[data-testid=drill-open-i1]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=drill-doc]").attributes("href")).toBe("/erp/purchasing/receipts/r1");
  });

  it("close failure shows reasons", async () => {
    stubApi(
      page({
        [`${P}/202611/checks`]: CLEAN,
        [`${P}/202611/preview`]: { items: [] },
        [`POST ${P}/202611/close`]: err(409, "period_not_ready", "不能結算", { reasons: ["上個月份尚未結算"] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=cost-error]").text()).toContain("上個月份尚未結算");
  });

  it("reopen locked explains", async () => {
    stubApi(page({ [`POST ${P}/202610/reopen`]: err(409, "period_locked", "10 月的營業稅已申報") }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=reopen-202610]").trigger("click");
    await wrapper.get("[data-testid=reopen-confirm]").trigger("click");
    await settle();
    const t = wrapper.get("[data-testid=reopen-error]").text();
    expect(t).toContain("不能重新開啟2026 年 10 月");
    expect(t).toContain("10 月的營業稅已申報");
    expect(t).not.toContain("period_locked");
  });

  it("reopen succeeds and reloads periods", async () => {
    let reopened = false;
    const fetchMock = stubApi(
      page({
        [P]: () => json(200, reopened ? [{ yyyymm: "202610", status: "open" }, { yyyymm: "202611", status: "open" }] : OPEN),
        [`POST ${P}/202610/reopen`]: () => {
          reopened = true;
          return json(200, { result: "202610" });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=reopen-202610]").trigger("click");
    await wrapper.get("[data-testid=reopen-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${P}/202610/reopen`)).toHaveLength(1);
    expect(wrapper.get("[data-testid=cost-done]").text()).toContain("已重新開啟");
    expect(wrapper.find("[data-testid=start-202610]").exists()).toBe(true);
  });

  it("worker paused banner on cost page", async () => {
    stubApi(page({ "/api/health": health({ worker_ok: false }) }));
    const { wrapper } = await mountApp("/erp/costing/close");
    expect(wrapper.get("[data-testid=worker-paused]").text()).toContain("背景作業暫停中");
  });
});

describe("inventory ledger", () => {
  const ROWS = {
    item: { code: "P000001", name: "茉莉綠茶" },
    opening_qty: "0",
    rows: [
      { date: "2026-11-02", doc_kind: "pur_receipt", doc_id: "r1", doc_no: "PR-202611-0001", summary: "進貨", in_qty: "10", out_qty: null, balance_qty: "10", amount_minor: 10000 },
      { date: "2026-11-03", doc_kind: "sal_shipment", doc_id: "s1", doc_no: "SH-202611-0001", summary: "出貨", in_qty: null, out_qty: "4", balance_qty: "6", amount_minor: -4400 },
    ],
  };
  const Q = "item_id=i1&warehouse_id=w1";

  it("serves the stock page link with balances, doc links and amounts", async () => {
    const fetchMock = stubApi(retailBase({ [`/api/v1/inventory/ledger?${Q}&format=json`]: ROWS, "/api/v1/inventory/items/i1": { id: "i1", code: "P000001", name: "茉莉綠茶" } }));
    const { wrapper } = await mountApp(`/erp/inventory/ledger?${Q}`);
    const rows = wrapper.findAll("[data-testid=ledger-row]");
    expect(rows).toHaveLength(2);
    expect(rows[1].get("[data-testid=ledger-balance]").text()).toBe("6");
    expect(rows[0].get("a").attributes("href")).toBe("/erp/purchasing/receipts/r1");
    expect(rows[0].text()).toContain("NT$ 100.00");
    expect(wrapper.get("[data-testid=ledger-print]").attributes("href")).toBe(`/erp/inventory/ledger/print?${Q}`);
    expect(callsTo(fetchMock, `/api/v1/inventory/ledger?${Q}&format=json`, "GET")).toHaveLength(1);
  });

  it("hides the amount column without amounts", async () => {
    const noAmount = { ...ROWS, rows: ROWS.rows.map(({ amount_minor: _a, ...r }) => r) };
    stubApi(retailBase({ [`/api/v1/inventory/ledger?${Q}&format=json`]: noAmount }, undefined, "warehouse"));
    const { wrapper } = await mountApp(`/erp/inventory/ledger?${Q}`);
    expect(wrapper.findAll("[data-testid=ledger-table] th").map((t) => t.text())).not.toContain("金額");
  });

  it("xlsx export goes through fetch with the company header", async () => {
    const fetchMock = stubApi(retailBase({ [`/api/v1/inventory/ledger?${Q}&format=json`]: ROWS, [`/api/v1/inventory/ledger?${Q}&format=xlsx`]: () => new Response("x", { status: 200 }) }));
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const { wrapper } = await mountApp(`/erp/inventory/ledger?${Q}`);
    expect(wrapper.find("a[download]").exists()).toBe(false);
    await wrapper.get("[data-testid=ledger-xlsx]").trigger("click");
    await settle();
    const call = fetchMock.mock.calls.find((c) => c[0] === `/api/v1/inventory/ledger?${Q}&format=xlsx`);
    expect(new Headers((call![1] as RequestInit).headers).get("X-Company-Id")).toBeTruthy();
  });

  it("reloads when the query changes", async () => {
    const fetchMock = stubApi(retailBase({ [`/api/v1/inventory/ledger?${Q}&format=json`]: ROWS, "/api/v1/inventory/ledger?item_id=i2&format=json": { ...ROWS, rows: [] } }));
    const { wrapper, router } = await mountApp(`/erp/inventory/ledger?${Q}`);
    await router.push("/erp/inventory/ledger?item_id=i2");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/inventory/ledger?item_id=i2&format=json", "GET")).toHaveLength(1);
    expect(wrapper.text()).toContain("沒有進出紀錄");
  });

  it("print view calls window.print", async () => {
    const print = vi.fn();
    vi.stubGlobal("print", print);
    stubApi(retailBase({ [`/api/v1/inventory/ledger?${Q}&format=json`]: ROWS }));
    const { wrapper } = await mountApp(`/erp/inventory/ledger/print?${Q}`);
    expect(wrapper.get("[data-testid=ledger-print]").text()).toContain("存貨明細帳");
    await wrapper.get("[data-testid=ledger-print-button]").trigger("click");
    expect(print).toHaveBeenCalled();
  });
});
