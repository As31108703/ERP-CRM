import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut, err } from "./erpDocHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("erp inventory pages", () => {
  it("stock page shows on hand committed available and pending block", async () => {
    stubApi(
      base("owner", {
        "/api/v1/inventory/balances?limit=50": {
          items: [{ item_id: "i1", code: "P000001", name: "茉莉綠茶", unit: "瓶", warehouse_id: "w1", warehouse_name: "總倉", on_hand: "10", committed: "3", available: "7" }],
          next_cursor: null,
        },
        "/api/v1/inventory/pending": {
          negative: [{ item_id: "i2", item_name: "紅茶", warehouse_name: "中山店", on_hand: "-2" }],
          expiring_lots: [{ item_id: "i3", item_name: "鮮奶", lot_no: "L1", expiry_date: "2026-11-20", qty: "4" }],
          below_reorder: [{ item_id: "i4", item_name: "烏龍茶", available: "1", reorder_point: "5" }],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/stock");
    const row = wrapper.get("[data-testid=stock-row]");
    expect(row.text()).toContain("茉莉綠茶");
    expect(row.get("[data-testid=stock-on_hand]").text()).toBe("10");
    expect(row.get("[data-testid=stock-committed]").text()).toBe("3");
    expect(row.get("[data-testid=stock-available]").text()).toBe("7");
    expect(row.get("[data-testid=stock-on_hand]").attributes("href")).toBe("/erp/inventory/ledger?item_id=i1&warehouse_id=w1");
    const pending = wrapper.get("[data-testid=stock-pending]").text();
    expect(pending).toContain("負庫存");
    expect(pending).toContain("紅茶");
    expect(pending).toContain("30 天內到期");
    expect(pending).toContain("L1");
    expect(pending).toContain("低於再訂購點");
    expect(pending).toContain("烏龍茶");
  });

  it("count page mobile entry", async () => {
    let counted: string | null = null;
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/counts/c1": () =>
          new Response(
            JSON.stringify(
              docOut("inv_count", "c1", {
                warehouse_name: "總倉",
                moves_since_snapshot: 2,
                lines: [{ id: "l1", item_id: "i1", item_code: "P000001", item_name: "茉莉綠茶", unit: "瓶", snapshot_qty: "10", counted_qty: counted }],
                next_action: { verb: "post", label: "過帳盤點" },
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        "PATCH /api/v1/inventory/counts/c1": (_u: string, init: RequestInit) => {
          counted = (JSON.parse(String(init.body)) as { lines: { counted_qty: string }[] }).lines[0].counted_qty;
          return new Response(JSON.stringify({ result: "c1" }), { status: 200, headers: { "Content-Type": "application/json" } });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/counts/c1");
    expect(wrapper.get("[data-testid=count-card-0]").text()).toContain("茉莉綠茶");
    expect(wrapper.get("[data-testid=count-card-0]").text()).toContain("帳面 10");
    const warn = wrapper.get("[data-testid=count-moves-warning]").text();
    expect(warn).toContain("2 筆");
    expect(warn).toContain("最好不要進出貨");
    const input = wrapper.get("[data-testid=count-input-0]");
    await input.setValue("8");
    await input.trigger("change");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/inventory/counts/c1", "PATCH");
    expect(bodyOf(patch)).toEqual({ lines: [{ id: "l1", counted_qty: "8" }] });
    expect(header(patch, "If-Match-Record")).toBe("3");
    expect((wrapper.get("[data-testid=count-input-0]").element as HTMLInputElement).value).toBe("8");
    // 清空代表未盤
    await input.setValue("");
    await input.trigger("change");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/inventory/counts/c1", "PATCH")[1])).toEqual({ lines: [{ id: "l1", counted_qty: null }] });
  });

  it("stock_insufficient message shown with next steps", async () => {
    const message = "中山店的『茉莉綠茶』只剩 3 瓶，這張要出 5 瓶。可以先從其他倉庫調撥，或把數量改成 3。";
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/transfers/t1": docOut("inv_transfer", "t1", {
          from_warehouse_id: "w2",
          to_warehouse_id: "w1",
          lines: [{ id: "l1", item_id: "i1", item_name: "茉莉綠茶", qty: "5" }],
          next_action: { verb: "post", label: "過帳調撥" },
        }),
        "POST /api/v1/inventory/transfers/t1/post": err(409, "stock_insufficient", message, { on_hand: "3" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/transfers/t1");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/inventory/transfers/t1/post")).toHaveLength(1);
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe(message);
  });
});
