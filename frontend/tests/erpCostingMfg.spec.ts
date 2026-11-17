import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { MFG_MODULES } from "./prodHarness";
import { hold } from "./quiet";
import { retailBase } from "./erpRetailHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const P = "/api/v1/costing/periods";
const PERIODS = [{ yyyymm: "202611", status: "open", closed_at: null, closed_by: null }];
const MFG_ON = { enabled: true, conversion_defaults: null, wip_open: [], subcontract_fee_missing: [] };
const checks = (manufacturing: Record<string, unknown> | null = MFG_ON, over: Record<string, unknown> = {}) => ({
  drafts: [],
  negative: [],
  preconditions: [],
  ...(manufacturing ? { manufacturing } : {}),
  ...over,
});

const cols = (material: number, labor = 0, overhead = 0, subcontract = 0) => ({ material, labor, overhead, subcontract });
const WO_S = { work_order_id: "wo-s", doc_no: "WO-202611-0001", item_id: "i-s", item_name: "半成品", open: cols(0), in: cols(100000, 60000, 30000), out: cols(100000, 60000, 30000), loss_minor: 0, end: cols(0), fg_qty: "10", hours: "6" };
const WO_F = { work_order_id: "wo-f", doc_no: "WO-202611-0002", item_id: "i-f", item_name: "支架", open: cols(0), in: cols(134000, 20000, 10000), out: cols(96000, 20000, 10000), loss_minor: 0, end: cols(38000), fg_qty: "4", hours: "2" };
const WO_LOSS = { work_order_id: "wo-x", doc_no: "WO-202611-0003", item_id: "i-f", item_name: "支架", open: cols(300), in: cols(0), out: cols(0), loss_minor: 300, end: cols(0), fg_qty: "0", hours: "0", notice: "工單 WO-202611-0003 本月沒有完工入庫，剩餘在製成本 3 元轉為生產損失" };

function page(over: Record<string, unknown> = {}, modules: string[] = MFG_MODULES) {
  return retailBase({ [P]: PERIODS, ...over }, modules);
}

async function startAndNext(wrapper: Awaited<ReturnType<typeof mountApp>>["wrapper"]): Promise<void> {
  await wrapper.get("[data-testid=start-202611]").trigger("click");
  await settle();
  await wrapper.get("[data-testid=cost-next]").trigger("click");
  await settle();
}

describe("cost close with manufacturing", () => {
  it("conversion step converts dollars to minor", async () => {
    const PREVIEW = `${P}/202611/preview?labor_minor=80000&overhead_minor=40000`;
    const fetchMock = stubApi(
      page({
        [`${P}/202611/checks`]: checks(),
        [PREVIEW]: { items: [], work_orders: [], allocation: { basis: "hours", notice: null } },
        [`POST ${P}/202611/close`]: { result: "202611" },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    expect(wrapper.find("[data-testid=conversion-step]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=conversion-defaults]").exists()).toBe(false);
    // 空白不能往下
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=conversion-error]").text()).toContain("直接人工");
    expect(callsTo(fetchMock, PREVIEW, "GET")).toHaveLength(0);
    await wrapper.get("[data-testid=conversion-labor]").setValue("800");
    await wrapper.get("[data-testid=conversion-overhead]").setValue("400");
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, PREVIEW, "GET")).toHaveLength(1);
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=confirm-text]").text()).toContain("直接人工 800 元、製造費用 400 元");
    await wrapper.get("[data-testid=cost-confirm]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/202611/close`)[0])).toEqual({ acknowledge_drafts: false, labor_minor: 80000, overhead_minor: 40000 });
  });

  it("defaults from accounting prefilled", async () => {
    const fetchMock = stubApi(
      page({
        [`${P}/202611/checks`]: checks({ ...MFG_ON, conversion_defaults: { labor_minor: 8000000, overhead_minor: 4000050 } }),
        [`${P}/202611/preview?labor_minor=8000000&overhead_minor=4000050`]: { items: [], work_orders: [], allocation: { basis: null, notice: null } },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    expect((wrapper.get("[data-testid=conversion-labor]").element as HTMLInputElement).value).toBe("80000");
    expect((wrapper.get("[data-testid=conversion-overhead]").element as HTMLInputElement).value).toBe("40000.5");
    expect(wrapper.get("[data-testid=conversion-defaults]").text()).toContain("這是總帳記錄的 11 月直接人工 80,000 元、製造費用 40,000.5 元");
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${P}/202611/preview?labor_minor=8000000&overhead_minor=4000050`, "GET")).toHaveLength(1);
  });

  it("step hidden without manufacturing", async () => {
    const fetchMock = stubApi(
      page(
        {
          [`${P}/202611/checks`]: checks(null),
          [`${P}/202611/preview`]: { items: [] },
          [`POST ${P}/202611/close`]: { result: "202611" },
        },
        ["crm", "inventory", "purchasing", "sales"],
      ),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    expect(wrapper.find("[data-testid=conversion-step]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=step-why]").text()).toContain("試算");
    expect(wrapper.find("[data-testid=wo-cost]").exists()).toBe(false);
    expect(callsTo(fetchMock, `${P}/202611/preview`, "GET")).toHaveLength(1);
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-confirm]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${P}/202611/close`)[0])).toEqual({ acknowledge_drafts: false });
  });

  it("step hidden when checks say manufacturing is not enabled", async () => {
    stubApi(page({ [`${P}/202611/checks`]: checks({ ...MFG_ON, enabled: false }), [`${P}/202611/preview`]: { items: [] } }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    expect(wrapper.find("[data-testid=conversion-step]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=step-why]").text()).toContain("試算");
  });

  it("work order cost table and allocation notice", async () => {
    stubApi(
      page({
        [`${P}/202611/checks`]: checks({ ...MFG_ON, conversion_defaults: { labor_minor: 10000, overhead_minor: 0 } }),
        [`${P}/202611/preview?labor_minor=10000&overhead_minor=0`]: {
          items: [],
          work_orders: [WO_S, WO_F, WO_LOSS],
          allocation: { basis: "material", notice: "本月沒有工時資料，改用材料成本比例分攤" },
        },
        [`${P}/202611/work-orders/wo-f?labor_minor=10000&overhead_minor=0`]: {
          moves: [
            { doc_kind: "mfg_issue", doc_id: "is1", doc_no: "IS-202611-0001", doc_date: "2026-11-03", label: "領料", qty: "6", value_minor: 114000 },
            { doc_kind: "mfg_fg_receipt", doc_id: "fg1", doc_no: "FG-202611-0001", doc_date: "2026-11-10", label: "完工轉出", qty: "4", value_minor: -126000 },
          ],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=allocation-notice]").text()).toBe("本月沒有工時資料，改用材料成本比例分攤");
    expect(wrapper.findAll("[data-testid=wo-cost-notice]").map((n) => n.text())).toEqual([WO_LOSS.notice]);
    const heads = wrapper.findAll("[data-testid=wo-cost-table] th").map((t) => t.text());
    for (const h of ["工單", "期初", "本月投入", "料", "工", "費", "委外", "轉出", "生產損失", "期末"]) expect(heads).toContain(h);
    const f = wrapper.get("[data-testid=wo-cost-row-wo-f]");
    expect(f.text()).toContain("WO-202611-0002 支架");
    // 後端的完工數量是字串 "0"：沒有完工入庫的工單不顯示「完工 0」
    expect(f.text()).toContain("完工 4");
    expect(wrapper.get("[data-testid=wo-cost-row-wo-x]").text()).not.toContain("完工");
    expect(f.get("[data-testid=wo-cost-in-material]").text()).toBe("NT$ 1,340.00");
    expect(f.get("[data-testid=wo-cost-in-labor]").text()).toBe("NT$ 200.00");
    expect(f.get("[data-testid=wo-cost-in-overhead]").text()).toBe("NT$ 100.00");
    expect(f.get("[data-testid=wo-cost-out]").text()).toBe("NT$ 1,260.00");
    expect(f.get("[data-testid=wo-cost-end]").text()).toBe("NT$ 380.00");
    await f.trigger("click");
    await settle();
    const docs = wrapper.findAll("[data-testid=wo-cost-doc]");
    expect(docs.map((d) => d.attributes("href"))).toEqual(["/erp/manufacturing/issues/is1", "/erp/manufacturing/fg-receipts/fg1"]);
    expect(wrapper.get("[data-testid=wo-cost-drill]").text()).toContain("WO-202611-0002");
  });

  it("a slow work order drilldown does not replace a later choice", async () => {
    let releaseSlow: () => void = () => undefined;
    const slow = hold(new Promise<void>((r) => (releaseSlow = r)));
    const moves = (doc_no: string) => ({ moves: [{ doc_kind: "mfg_issue", doc_id: doc_no, doc_no, doc_date: "2026-11-03", label: "領料", qty: "1", value_minor: 100 }] });
    stubApi(
      page({
        [`${P}/202611/checks`]: checks({ ...MFG_ON, conversion_defaults: { labor_minor: 0, overhead_minor: 0 } }),
        [`${P}/202611/preview?labor_minor=0&overhead_minor=0`]: { items: [], work_orders: [WO_S, WO_F], allocation: { basis: "hours", notice: null } },
        [`${P}/202611/work-orders/wo-s?labor_minor=0&overhead_minor=0`]: async () => {
          await slow;
          return new Response(JSON.stringify(moves("MI-SLOW")), { status: 200, headers: { "Content-Type": "application/json" } });
        },
        [`${P}/202611/work-orders/wo-f?labor_minor=0&overhead_minor=0`]: moves("MI-FAST"),
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    // 先點半成品（回應很慢），再點支架：最後顯示的是支架
    void wrapper.get("[data-testid=wo-cost-row-wo-s]").trigger("click");
    await wrapper.get("[data-testid=wo-cost-row-wo-f]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=wo-cost-drill]").text()).toContain("MI-FAST");
    releaseSlow();
    await settle();
    expect(wrapper.get("[data-testid=wo-cost-drill]").text()).toContain("WO-202611-0002");
    expect(wrapper.get("[data-testid=wo-cost-drill]").text()).not.toContain("MI-SLOW");
  });

  it("no allocation notice when the backend gives none", async () => {
    stubApi(
      page({
        [`${P}/202611/checks`]: checks({ ...MFG_ON, conversion_defaults: { labor_minor: 80000, overhead_minor: 40000 } }),
        [`${P}/202611/preview?labor_minor=80000&overhead_minor=40000`]: { items: [], work_orders: [WO_S], allocation: { basis: "hours", notice: null } },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await startAndNext(wrapper);
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=wo-cost-row-wo-s]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=allocation-notice]").exists()).toBe(false);
  });

  it("subcontract fee missing blocks with link", async () => {
    stubApi(
      page({
        [`${P}/202611/checks`]: checks(
          {
            ...MFG_ON,
            wip_open: [{ work_order_id: "wo-f", doc_no: "WO-202611-0002", item_name: "支架" }],
            subcontract_fee_missing: [{ fg_receipt_id: "fg7", doc_no: "FG-202611-0007", work_order_no: "WO-202611-0005" }],
          },
          { preconditions: [{ code: "subcontract_fee_filled", message: "委外工單 WO-202611-0005 的完工入庫 FG-202611-0007 還沒填加工費" }] },
        ),
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    const fee = wrapper.get("[data-testid=check-fee-missing]");
    expect(fee.text()).toContain("還沒填加工費的委外完工入庫");
    expect(fee.text()).toContain("FG-202611-0007");
    expect(fee.get("[data-testid=fee-fix-link]").attributes("href")).toBe("/erp/manufacturing/fg-receipts/fg7");
    // 同一件事不在「還不能結算的原因」重複
    expect(wrapper.find("[data-testid=check-preconditions]").exists()).toBe(false);
    expect((wrapper.get("[data-testid=cost-next]").element as HTMLButtonElement).disabled).toBe(true);
    // 未完工的工單只提示
    expect(wrapper.get("[data-testid=check-wip-open]").text()).toContain("WO-202611-0002");
    expect(wrapper.find("[data-testid=check-ok]").exists()).toBe(false);
  });

  it("open work orders only hint and do not block", async () => {
    stubApi(page({ [`${P}/202611/checks`]: checks({ ...MFG_ON, wip_open: [{ work_order_id: "wo-f", doc_no: "WO-202611-0002", item_name: "支架" }] }) }));
    const { wrapper } = await mountApp("/erp/costing/close");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    const wip = wrapper.get("[data-testid=check-wip-open]");
    expect(wip.text()).toContain("未完工但已領料的工單");
    expect(wip.get("a").attributes("href")).toBe("/erp/manufacturing/work-orders/wo-f");
    expect((wrapper.get("[data-testid=cost-next]").element as HTMLButtonElement).disabled).toBe(false);
  });
});
