import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { callsTo, mountApp, resetClient, stubApi } from "./authHarness";
import { retailBase } from "./erpRetailHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const EV = (over: Record<string, unknown>) => ({ id: 1, seq: 1, event_type: "x", occurred_on: "2026-11-30", doc_kind: null, doc_id: null, doc_no: null, reverses_event_id: null, actor_kind: "account", actor_account_id: null, payload: {}, created_at: "2026-11-30T01:00:00Z", ...over });

describe("events page", () => {
  it("lists events with doc links and correct units", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/erp/events?limit=50": {
          items: [
            EV({ id: 3, seq: 3, event_type: "cost.period_closed", payload: { schema: 1, yyyymm: "202611", cogs: { shipment: { goods: 440000 }, store_sale: { goods: 60000 } } } }),
            EV({ id: 2, seq: 2, event_type: "sales.shipment_posted", doc_kind: "sal_shipment", doc_id: "s1", doc_no: "SH-202611-0001", payload: { schema: 1, total: 1050 } }),
            EV({ id: 1, seq: 1, event_type: "purchasing.receipt_posted", doc_kind: "pur_receipt", doc_id: "r1", doc_no: "PR-202611-0001", payload: { schema: 1, total_minor: 12345 } }),
          ],
          next_cursor: null,
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/events");
    const rows = wrapper.findAll("[data-testid=event-row]");
    expect(rows).toHaveLength(3);
    expect(rows[0].get("[data-testid=event-type]").text()).toBe("cost.period_closed");
    expect(rows[0].get("[data-testid=event-amount]").text()).toBe("銷貨成本 NT$ 5,000.00");
    expect(rows[1].get("[data-testid=event-amount]").text()).toBe("NT$ 1,050");
    expect(rows[1].get("[data-testid=event-doc]").attributes("href")).toBe("/erp/sales/shipments/s1");
    expect(rows[2].get("[data-testid=event-amount]").text()).toBe("NT$ 123.45");
    expect(callsTo(fetchMock, "/api/v1/erp/events?limit=50", "GET")).toHaveLength(1);
  });

  it("is hidden without cost:read", async () => {
    stubApi(retailBase({ "/api/v1/erp/events?limit=50": { items: [], next_cursor: null } }, undefined, "sales"));
    const { router } = await mountApp("/erp/events");
    expect(router.currentRoute.value.path).not.toBe("/erp/events");
  });
});
