import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { callsTo, mountApp, resetClient, stubApi, settle } from "./authHarness";
import { docOut } from "./erpDocHarness";
import { retailBase } from "./erpRetailHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const LINES = [
  { id: "l1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000, net_minor: 10000 },
  { id: "l2", item_id: "i2", item_name: "紅茶", qty: "1", unit_price_minor: 3000, net_minor: 3000 },
];
const SO = docOut("sal_order", "o1", { status: "confirmed", customer_id: "c1", lines: LINES });
const EST = "/api/v1/costing/estimates?item_ids=i1,i2";

describe("estimated margin", () => {
  it("estimated margin with source label", async () => {
    stubApi(
      retailBase({
        "/api/v1/sales/sales-orders/o1": SO,
        [EST]: { estimates: { i1: { unit_cost_minor: 3000, source: "purchase_price" }, i2: { unit_cost_minor: null, source: null } } },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await settle();
    const first = wrapper.get("[data-testid=est-margin-0]").text();
    expect(first).toContain("NT$ 40.00");
    expect(first).toContain("暫估");
    expect(wrapper.get("[data-testid=est-margin-1]").text()).toContain("尚未有成本");
    expect(wrapper.get("[data-testid=est-margin-1]").text()).not.toContain("暫估");
  });

  it("line discount uses net_minor and stock_qty", async () => {
    stubApi(
      retailBase({
        "/api/v1/sales/shipments/sh1": docOut("sal_shipment", "sh1", {
          status: "posted",
          lines: [{ id: "l1", item_id: "i1", item_name: "綠茶", qty: "1", stock_qty: "12", unit_price_minor: 10000, discount_pct: 10, net_minor: 9000 }],
        }),
        "/api/v1/costing/estimates?item_ids=i1": { estimates: { i1: { unit_cost_minor: 500, source: "last_close" } } },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/sh1");
    await settle();
    // 9000 − 500 × 12 = 3000
    expect(wrapper.get("[data-testid=est-margin-0]").text()).toContain("NT$ 30.00");
    expect(wrapper.find("[data-testid=est-badge]").exists()).toBe(false);
  });

  it("adjustment lines and null net show a dash, never NaN or zero", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/sales/shipments/sh1": docOut("sal_shipment", "sh1", {
          status: "posted",
          lines: [
            { id: "l1", line_kind: "adjustment", description: "折讓", qty: "0", net_minor: -500 },
            { id: "l2", item_id: "i1", item_name: "綠茶", qty: "1", net_minor: null },
          ],
        }),
        "/api/v1/costing/estimates?item_ids=i1": { estimates: { i1: { unit_cost_minor: 500, source: "last_close" } } },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/sh1");
    await settle();
    expect(wrapper.get("[data-testid=est-margin-0]").text()).toContain("—");
    expect(wrapper.get("[data-testid=est-margin-1]").text()).toContain("—");
    expect(wrapper.get("[data-testid=est-margin]").text()).not.toMatch(/NaN|NT\$ 0\.00/);
    expect(callsTo(fetchMock, "/api/v1/costing/estimates?item_ids=i1", "GET")).toHaveLength(1);
  });

  it("does not call estimates without cost:read", async () => {
    const fetchMock = stubApi(retailBase({ "/api/v1/sales/sales-orders/o1": SO, [EST]: { estimates: {} } }, undefined, "sales"));
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await settle();
    expect(wrapper.find("[data-testid=est-margin]").exists()).toBe(false);
    expect(callsTo(fetchMock, EST, "GET")).toHaveLength(0);
  });
});
