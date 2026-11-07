import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut } from "./erpDocHarness";
import { json } from "./overviewHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const QL = [{ id: "ql1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000 }];

describe("erp document review fixes", () => {
  it("secondary actions beside next_action", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", { status: "sent", lines: QL, next_action: { verb: "accept", label: "客戶接受報價" }, secondary_actions: [{ verb: "decline", label: "客戶拒絕" }, { verb: "accept", label: "客戶接受報價" }] }),
        "POST /api/v1/sales/quotes/q1/decline": { result: "q1" },
        "/api/v1/purchasing/orders/p1": docOut("pur_order", "p1", { status: "confirmed", lines: QL, secondary_actions: [{ verb: "close", label: "結案" }] }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=verb-decline]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/quotes/q1/decline")).toHaveLength(1);
    expect(wrapper.find("[data-testid=verb-send]").exists()).toBe(false);
    // 與主要動作重複的不再列一次
    expect(wrapper.find("[data-testid=verb-accept]").exists()).toBe(false);
    await router.push("/erp/purchasing/orders/p1");
    await settle();
    expect(wrapper.get("[data-testid=verb-close]").text()).toBe("結案");
  });

  it("sales return allowance only line", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/returns/r1": docOut("sal_return", "r1", {
          disposition: "restock",
          lines: [{ id: "rl1", shipment_line_id: "sl1", item_id: "i1", item_name: "綠茶", qty: "1", shipped_qty: "3", returned_qty: "0" }],
        }),
        "PATCH /api/v1/sales/returns/r1": { result: "r1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/returns/r1");
    await wrapper.get("[data-testid=line-qty-0]").setValue("0");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/returns/r1", "PATCH")).toHaveLength(0);
    await wrapper.get("[data-testid=line-allowance-0]").setValue("50");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/sales/returns/r1", "PATCH");
    expect((bodyOf(patch).lines as Record<string, unknown>[])[0]).toMatchObject({ shipment_line_id: "sl1", qty: "0", allowance: "50" });
  });

  it("price_includes_tax is only sent when changed and numbers are validated", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/orders/p1": docOut("pur_order", "p1", { supplier_id: "s1", price_includes_tax: false, lines: QL }),
        "PATCH /api/v1/purchasing/orders/p1": { result: "p1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/orders/p1");
    await wrapper.get("[data-testid=hdr-order_discount]").setValue("abc");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/purchasing/orders/p1", "PATCH")).toHaveLength(0);
    expect(wrapper.get("[data-testid=doc-error]").text()).toContain("整張折扣");
    await wrapper.get("[data-testid=hdr-order_discount]").setValue("10");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const body = bodyOf(callsTo(fetchMock, "/api/v1/purchasing/orders/p1", "PATCH")[0]);
    expect(body).not.toHaveProperty("price_includes_tax");
    expect(body.order_discount).toBe(10);
  });

  it("receipt unit toggle converts price and new lines get unit and expiry", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/receipts/r1": docOut("pur_receipt", "r1", { supplier_id: "s1", doc_date: "2026-11-05", lines: [] }),
        "POST /api/v1/inventory/items/match": { matches: { P1: { item_id: "i1", item_type: "goods", tax_type: "taxable", archived: false } } },
        "/api/v1/inventory/items/i1": {
          id: "i1", code: "P1", name: "綠茶", purchase_unit: "箱", stock_unit: "瓶", purchase_factor: 12, lot_tracked: true, shelf_life_days: 10,
        },
        "PATCH /api/v1/purchasing/receipts/r1": { result: "r1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/receipts/r1");
    await wrapper.get("[data-testid=line-item-0]").trigger("paste", { clipboardData: { getData: () => "P1\t2\t600\n" } });
    await settle();
    await settle();
    expect((wrapper.get("[data-testid=line-unit-0]").element as HTMLSelectElement).value).toBe("purchase");
    expect(wrapper.get("[data-testid=unit-note-0]").text()).toContain("24 瓶");
    expect((wrapper.get("[data-testid=line-expiry-0]").element as HTMLInputElement).value).toBe("2026-11-15");
    await wrapper.get("[data-testid=line-unit-0]").setValue("stock");
    expect((wrapper.get("[data-testid=line-unit_price-0]").element as HTMLInputElement).value).toBe("50");
    await wrapper.get("[data-testid=line-expiry-0]").setValue("2026-12-01");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const line = (bodyOf(callsTo(fetchMock, "/api/v1/purchasing/receipts/r1", "PATCH")[0]).lines as Record<string, unknown>[])[0];
    expect(line).toMatchObject({ item_id: "i1", qty: "2", unit: "stock", unit_price_minor: 5000, expiry_date: "2026-12-01" });
  });

  it("order shortages never show ids, draft can void, customer optional, unknown warnings generic", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", {
          status: "draft",
          warnings: ["something_new"],
          shortages: [{ item_id: "i1", shortfall: "3" }, { item_id: "zz-uuid", shortfall: "1" }],
          lines: QL,
          void: { allowed: true, reason: null, alternative: null },
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    const text = wrapper.get("[data-testid=order-shortages]").text();
    expect(text).toContain("綠茶 缺 3");
    expect(text).toContain("某項商品 缺 1");
    expect(text).not.toContain("zz-uuid");
    expect(wrapper.get("[data-testid=doc-warnings]").text()).not.toContain("something_new");
    expect(wrapper.get("[data-testid=hdr-customer_id]").element.closest("label")!.textContent).not.toContain("*");
    expect(wrapper.find("[data-testid=doc-void]").exists()).toBe(true);
  });

  it("deal lost without version shows message and count card shows lot", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", { status: "declined", deal_id: "d1", suggest_deal_lost: true, lines: QL }),
        "/api/v1/inventory/counts/c1": () => json(200, docOut("inv_count", "c1", { lines: [{ id: "l1", item_name: "鮮奶", lot_no: "L9", snapshot_qty: "1", counted_qty: null }] })),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=deal-lost-reason]").setValue("太貴");
    await wrapper.get("[data-testid=deal-lost-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=deal-lost-error]").text()).toContain("最新版本");
    expect(callsTo(fetchMock, "/api/v1/crm/deals/d1", "PATCH")).toHaveLength(0);
    await router.push("/erp/inventory/counts/c1");
    await settle();
    expect(wrapper.get("[data-testid=count-lot]").text()).toContain("L9");
  });
});
