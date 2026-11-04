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
  { id: "l1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000 },
  { id: "l2", item_id: "i2", item_name: "紅茶", qty: "1", unit_price_minor: 3000 },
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

  it("last close cost is not labelled as estimate", async () => {
    stubApi(
      retailBase({
        "/api/v1/sales/shipments/sh1": docOut("sal_shipment", "sh1", { status: "posted", lines: [LINES[0]] }),
        "/api/v1/costing/estimates?item_ids=i1": { estimates: { i1: { unit_cost_minor: 2000, source: "last_close" } } },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/sh1");
    await settle();
    expect(wrapper.get("[data-testid=est-margin-0]").text()).toContain("NT$ 60.00");
    expect(wrapper.find("[data-testid=est-badge]").exists()).toBe(false);
  });

  it("does not call estimates without cost:read", async () => {
    const fetchMock = stubApi(retailBase({ "/api/v1/sales/sales-orders/o1": SO, [EST]: { estimates: {} } }, undefined, "sales"));
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await settle();
    expect(wrapper.find("[data-testid=est-margin]").exists()).toBe(false);
    expect(callsTo(fetchMock, EST, "GET")).toHaveLength(0);
  });
});
