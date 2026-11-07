import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut } from "./erpDocHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("erp purchasing pages", () => {
  it("po to receipt prefills remaining qty", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/orders/p1": docOut("pur_order", "p1", {
          status: "confirmed",
          supplier_id: "s1",
          lines: [{ id: "pl1", item_id: "i1", item_name: "綠茶", qty: "5", received_qty: "3", unit_price_minor: 5000 }],
          next_action: null,
        }),
        "POST /api/v1/purchasing/receipts": { result: "r1" },
        "/api/v1/purchasing/receipts/r1": docOut("pur_receipt", "r1", {
          source_kind: "pur_order",
          source_id: "p1",
          supplier_id: "s1",
          lines: [{ id: "rl1", item_id: "i1", item_name: "綠茶", qty: "2", unit: "stock", unit_price_minor: 5000, source_line_id: "pl1" }],
          next_action: { verb: "post", label: "過帳進貨" },
        }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/purchasing/orders/p1");
    await wrapper.get("[data-testid=convert-receipt]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/purchasing/receipts");
    expect(bodyOf(post)).toEqual({ source_kind: "pur_order", source_id: "p1" });
    expect(router.currentRoute.value.path).toBe("/erp/purchasing/receipts/r1");
    expect((wrapper.get("[data-testid=line-qty-0]").element as HTMLInputElement).value).toBe("2");
    expect((wrapper.get("[data-testid=line-unit_price-0]").element as HTMLInputElement).value).toBe("50");
  });

  it("receipt purchase unit toggle", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/receipts/r1": docOut("pur_receipt", "r1", {
          supplier_id: "s1",
          warnings: [{ code: "over_receipt", label: "這次進貨的數量超過採購量，仍可過帳。" }],
          lines: [
            { id: "rl1", item_id: "i1", item_name: "綠茶", qty: "2", unit: "purchase", purchase_unit: "箱", stock_unit: "個", purchase_factor: 12, unit_price_minor: 60000 },
            { id: "rl2", item_id: "i2", item_name: "紅茶", qty: "3", unit: "stock", purchase_unit: "個", stock_unit: "個", purchase_factor: 1, unit_price_minor: 1000 },
          ],
          next_action: { verb: "post", label: "過帳進貨" },
        }),
        "PATCH /api/v1/purchasing/receipts/r1": { result: "r1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/receipts/r1");
    expect(wrapper.get("[data-testid=doc-warnings]").text()).toContain("超過採購量");
    expect(wrapper.get("[data-testid=unit-note-0]").text()).toContain("24 個");
    // 換算係數 1 的商品沒有單位切換
    expect(wrapper.find("[data-testid=line-unit-1]").exists()).toBe(false);
    await wrapper.get("[data-testid=line-unit-0]").setValue("stock");
    expect(wrapper.get("[data-testid=unit-note-0]").text()).toContain("2 個");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/purchasing/receipts/r1", "PATCH");
    const lines = bodyOf(patch).lines as Record<string, unknown>[];
    expect(lines[0]).toMatchObject({ item_id: "i1", qty: "2", unit: "stock", unit_price_minor: 5000 });
    expect(lines[0]).not.toHaveProperty("source_line_id");
  });

  it("replenish creates draft orders grouped by supplier", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/replenishment": {
          items: [
            { item_id: "i1", item_code: "P000001", item_name: "綠茶", supplier_id: "s1", supplier_name: "大大貿易", qty: "24", reason: "可售量低於再訂購點", estimated_minor: 120000 },
            { item_id: "i2", item_code: "P000002", item_name: "紅茶", supplier_id: "s2", supplier_name: "小小商行", qty: "5", reason: "可售量低於再訂購點", estimated_minor: 5000 },
            { item_id: "i3", item_code: "P000003", item_name: "烏龍茶", supplier_id: "s1", supplier_name: "大大貿易", qty: "6", reason: "可售量低於再訂購點", estimated_minor: 9000 },
          ],
        },
        "POST /api/v1/purchasing/replenishment/create_orders": { result: "po1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/replenishment");
    expect(wrapper.findAll("[data-testid=replenish-row]")).toHaveLength(3);
    await wrapper.get("[data-testid=replenish-qty-1]").setValue("8");
    await wrapper.get("[data-testid=replenish-pick-2]").setValue(false);
    await wrapper.get("[data-testid=replenish-create]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/purchasing/replenishment/create_orders");
    expect(bodyOf(post)).toEqual({
      lines: [
        { item_id: "i1", supplier_id: "s1", qty: "24" },
        { item_id: "i2", supplier_id: "s2", qty: "8" },
      ],
    });
    const done = wrapper.get("[data-testid=replenish-done]").text();
    expect(done).toContain("草稿");
    expect(done).toContain("2 家供應商");
    expect(wrapper.get("[data-testid=replenish-done] a").attributes("href")).toBe("/erp/purchasing/orders/po1");
  });
});
