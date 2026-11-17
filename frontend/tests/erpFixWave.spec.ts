import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { statusText } from "../src/modules/shared/production/docStatus";
import { GENERIC_WARNING, warningText } from "../src/modules/shared/production/warnings";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut } from "./erpDocHarness";
import { health, retailBase } from "./erpRetailHarness";
import { json } from "./overviewHarness";
import { hold } from "./quiet";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const ITEM = { id: "ol1", line_kind: "item", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000 };
const ADJ = { id: "ol2", line_kind: "adjustment", item_id: null, item_code: null, item_name: null, description: "平台折扣", qty: "1", unit_price_minor: -3000, amount_minor: -3000 };
const TWO_WH = { items: [{ id: "w1", code: "W1", name: "總倉", kind: "warehouse", archived_at: null }, { id: "w2", code: "W2", name: "門市", kind: "store", archived_at: null }] };
const ONE_WH = { items: [{ id: "w1", code: "W1", name: "總倉", kind: "warehouse", archived_at: null }] };

describe("SP2A fix wave: DocWorkbench", () => {
  it("adjustment lines are skipped on save and an item-less adjustment line does not block", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { lines: [ITEM, ADJ] }),
        "PATCH /api/v1/sales/sales-orders/o1": { result: "o1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.find("[data-testid=line-item-1]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=fixed-lines]").text()).toContain("平台折扣");
    await wrapper.get("[data-testid=line-qty-0]").setValue("3");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=doc-error]").exists()).toBe(false);
    const [patch] = callsTo(fetchMock, "/api/v1/sales/sales-orders/o1", "PATCH");
    const lines = bodyOf(patch).lines as Record<string, unknown>[];
    expect(lines).toHaveLength(1);
    expect(lines[0]).toMatchObject({ item_id: "i1", qty: "3" });
  });

  it("a header-only change does not resend the lines", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { lines: [ITEM, ADJ] }),
        "PATCH /api/v1/sales/sales-orders/o1": { result: "o1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await wrapper.get("[data-testid=hdr-notes]").setValue("下午送");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const body = bodyOf(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1", "PATCH")[0]);
    expect(body.notes).toBe("下午送");
    expect(body).not.toHaveProperty("lines");
  });

  it("a cleared header field is sent as null; an empty one stays unsent", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", { customer_id: "c1", customer_name: "好客", valid_until: "2026-12-01", notes: null, lines: [ITEM] }),
        "PATCH /api/v1/sales/quotes/q1": { result: "q1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=hdr-valid_until]").setValue("");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const body = bodyOf(callsTo(fetchMock, "/api/v1/sales/quotes/q1", "PATCH")[0]);
    expect(body.valid_until).toBeNull();
    expect(body).not.toHaveProperty("notes");
    expect(body).not.toHaveProperty("order_discount");
  });

  it("buttons stay disabled until the reload after save finishes", async () => {
    let gets = 0;
    let release: () => void = () => {};
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": () => {
          gets += 1;
          const body = docOut("sal_order", "o1", { row_version: gets, lines: [ITEM], next_action: { verb: "confirm", label: "確認訂單" } });
          if (gets === 1) return json(200, body);
          return hold(
            new Promise<Response>((resolve) => {
              release = () => resolve(json(200, body));
            }),
          );
        },
        "PATCH /api/v1/sales/sales-orders/o1": { result: "o1" },
        "POST /api/v1/sales/sales-orders/o1/confirm": { result: "o1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await wrapper.get("[data-testid=hdr-notes]").setValue("改一下");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1", "PATCH")).toHaveLength(1);
    expect((wrapper.get("[data-testid=doc-primary]").element as HTMLButtonElement).disabled).toBe(true);
    expect((wrapper.get("[data-testid=doc-save]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1/confirm")).toHaveLength(0);
    release();
    await settle();
    expect((wrapper.get("[data-testid=doc-primary]").element as HTMLButtonElement).disabled).toBe(false);
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1/confirm")).toHaveLength(1);
  });

  it("null cost shows 月結後才有成本 instead of zero", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", {
          status: "posted",
          total_cost_minor: null,
          gross_margin_minor: null,
          lines: [{ ...ITEM, id: "sl1", cost_minor: null }],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/s1");
    expect(wrapper.get("[data-testid=doc-cost]").text()).toBe("成本 月結後才有成本");
    expect(wrapper.get("[data-testid=doc-margin]").text()).toBe("毛利 月結後才有成本");
    expect(wrapper.get("[data-testid=line-cost-0]").text()).toBe("—");
    expect(wrapper.text()).not.toContain("NT$ 0.00");
  });

  it("write forms and buttons are hidden without the page's write permission; the primary action follows the backend", async () => {
    stubApi(
      base("bookkeeper", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "confirmed", lines: [ITEM], next_action: null }),
        "/api/v1/purchasing/receipts/r1": docOut("pur_receipt", "r1", { status: "posted", supplier_id: "s1", supplier_name: "大和", lines: [ITEM] }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.find("[data-testid=deposit-form]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=verb-close]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=convert-shipment]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=doc-primary]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=doc-void]").exists()).toBe(false);
    await router.push("/erp/purchasing/receipts/r1");
    await settle();
    expect(wrapper.find("[data-testid=supplier-invoice]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=convert-return]").exists()).toBe(false);
  });

  it("warning objects show the backend label; a bare code shows one generic sentence", async () => {
    stubApi(
      base("owner", {
        "/api/v1/inventory/adjustments/a1": docOut("inv_adjust", "a1", { reason: "other", lines: [ITEM], next_action: { verb: "post", label: "確認調整" } }),
        "POST /api/v1/inventory/adjustments/a1/post": { result: "a1", warnings: [{ code: "month_end_negative", label: "10 月底的庫存會變成負數，月結前請處理。" }, "brand_new_code"] },
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/adjustments/a1");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    const text = wrapper.get("[data-testid=doc-warnings]").text();
    expect(text).toContain("10 月底的庫存會變成負數");
    expect(text).toContain(GENERIC_WARNING);
    expect(text).not.toContain("month_end_negative");
    expect(text).not.toContain("brand_new_code");
    expect(warningText({ code: "x" })).toBe(GENERIC_WARNING);
  });

  it("status text comes only from the backend label", () => {
    expect(statusText({ status: "partially_shipped", status_label: "部分出貨" })).toBe("部分出貨");
    // 沒有後端名稱時不查前端表（原樣顯示）
    expect(statusText({ status: "closed" })).toBe("closed");
  });
});

describe("SP2A fix wave: price rules", () => {
  it("quote line shows the applied rule and 不套用 sends remove_rule without the rule price", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", {
          customer_id: "c1",
          customer_name: "好客",
          lines: [{ ...ITEM, id: "ql1", unit_price_minor: 4500, discount_pct: "10", discount_minor: 200, applied_rule_id: "r1", applied_rule_label: "會員九折", remove_rule: false }],
        }),
        "PATCH /api/v1/sales/quotes/q1": { result: "q1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/quotes/q1");
    expect(wrapper.get("[data-testid=rule-label-0]").text()).toContain("會員九折");
    await wrapper.get("[data-testid=rule-off-0]").setValue(true);
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const line = (bodyOf(callsTo(fetchMock, "/api/v1/sales/quotes/q1", "PATCH")[0]).lines as Record<string, unknown>[])[0];
    expect(line.remove_rule).toBe(true);
    expect(line).not.toHaveProperty("unit_price_minor");
    expect(line).not.toHaveProperty("discount_pct");
    expect(line.discount_minor).toBe(200);
  });

  it("read-only order and shipment show the rule label", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "confirmed", lines: [{ ...ITEM, applied_rule_label: "週年慶 95 折", remove_rule: false }] }),
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", { status: "posted", lines: [{ ...ITEM, applied_rule_label: "週年慶 95 折" }] }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.get("[data-testid=line-rule-0]").text()).toBe("週年慶 95 折");
    await router.push("/erp/sales/shipments/s1");
    await settle();
    expect(wrapper.get("[data-testid=shipment-rules]").text()).toContain("週年慶 95 折");
  });
});

describe("SP2A fix wave: party pickers", () => {
  it("existing doc shows the saved supplier name and searching sends q instead of limit=200", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/orders/p1": docOut("pur_order", "p1", { supplier_id: "s9", supplier_name: "遠方供應商", lines: [ITEM] }),
        "/api/v1/purchasing/suppliers?limit=20": { items: [{ id: "s1", name: "大和" }], next_cursor: null },
        "/api/v1/purchasing/suppliers?q=%E9%81%A0&limit=20": { items: [{ id: "s9", name: "遠方供應商" }, { id: "s8", name: "遠東" }], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/orders/p1");
    const select = wrapper.get("[data-testid=hdr-supplier_id]");
    expect((select.element as HTMLSelectElement).value).toBe("s9");
    expect(select.text()).toContain("遠方供應商");
    await wrapper.get("[data-testid=hdr-supplier_id-q]").setValue("遠");
    await wrapper.get("[data-testid=hdr-supplier_id-q]").trigger("keydown", { key: "Enter" });
    await settle();
    expect(callsTo(fetchMock, "/api/v1/purchasing/suppliers?q=%E9%81%A0&limit=20", "GET").length).toBeGreaterThan(0);
    expect(select.text()).toContain("遠東");
    expect(fetchMock.mock.calls.some((c) => String(c[0]).includes("limit=200"))).toBe(false);
  });

  it("typing searches after a pause (debounced)", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/crm/customers?limit=20": { items: [], next_cursor: null },
        "/api/v1/crm/customers?q=%E5%A5%BD%E5%AE%A2&limit=20": { items: [{ id: "c1", name: "好客", archived_at: null, row_version: 1, profile: null }], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/quotes/new");
    await wrapper.get("[data-testid=hdr-customer_id-q]").setValue("好");
    await wrapper.get("[data-testid=hdr-customer_id-q]").setValue("好客");
    expect(fetchMock.mock.calls.filter((c) => String(c[0]).includes("q="))).toHaveLength(0);
    await new Promise((r) => setTimeout(r, 450));
    await settle();
    const searched = fetchMock.mock.calls.filter((c) => String(c[0]).includes("q="));
    expect(searched).toHaveLength(1);
    expect(wrapper.get("[data-testid=hdr-customer_id]").text()).toContain("好客");
  });
});

describe("SP2A fix wave: replenishment", () => {
  it("rows without a supplier use the searchable picker; a null estimate is hidden", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/replenishment": { items: [{ item_id: "i1", item_name: "綠茶", supplier_id: null, qty: "5", reason: "低於再訂購點", estimated_minor: null }] },
        "/api/v1/purchasing/suppliers?limit=20": { items: [{ id: "s1", name: "大和" }], next_cursor: null },
        "POST /api/v1/purchasing/replenishment/create_orders": { result: "p1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/purchasing/replenishment");
    await settle();
    expect(wrapper.get("[data-testid=replenish-row]").text()).not.toContain("預估");
    expect(fetchMock.mock.calls.some((c) => String(c[0]).includes("limit=200"))).toBe(false);
    await wrapper.get("[data-testid=replenish-supplier-0]").setValue("s1");
    await wrapper.get("[data-testid=replenish-create]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/purchasing/replenishment/create_orders")[0])).toEqual({ lines: [{ item_id: "i1", supplier_id: "s1", qty: "5" }] });
  });
});

describe("SP2A fix wave: pages", () => {
  it("quote has the order discount field and print uses backend amount_minor", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", { customer_id: "c1", order_discount: null, lines: [ITEM] }),
        "PATCH /api/v1/sales/quotes/q1": { result: "q1" },
        "/api/v1/sales/quotes/q2": docOut("sal_quote", "q2", { status: "sent", lines: [{ ...ITEM, discount_pct: "10", amount_minor: 8550, net_minor: 8143 }], total: 85.5 }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=hdr-order_discount]").setValue("30");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/sales/quotes/q1", "PATCH")[0]).order_discount).toBe(30);
    await router.push("/erp/sales/quotes/q2/print");
    await settle();
    const row = wrapper.get("[data-testid=quote-print] tbody tr").text();
    expect(row).toContain("85.50");
    expect(row).not.toContain("90.00");
  });

  it("order keepKeys carry discount_minor; shortages keyed by item and warehouse", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", {
          lines: [{ ...ITEM, discount_minor: 300 }],
          shortages: [
            { item_id: "i1", item_name: "綠茶", warehouse_id: "w1", warehouse_name: "總倉", shortfall: "2" },
            { item_id: "i1", item_name: "綠茶", warehouse_id: "w2", warehouse_name: "門市", shortfall: "1" },
          ],
        }),
        "PATCH /api/v1/sales/sales-orders/o1": { result: "o1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    const items = wrapper.findAll("[data-testid=order-shortages] li");
    expect(items).toHaveLength(2);
    expect(items[0].text()).toContain("總倉");
    expect(items[1].text()).toContain("門市");
    expect(warn.mock.calls.some((c) => String(c[0]).includes("Duplicate keys"))).toBe(false);
    await wrapper.get("[data-testid=line-qty-0]").setValue("4");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const line = (bodyOf(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1", "PATCH")[0]).lines as Record<string, unknown>[])[0];
    expect(line.discount_minor).toBe(300);
    warn.mockRestore();
  });

  it("deposit accepts whole yuan only", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "confirmed", lines: [ITEM] }),
        "POST /api/v1/sales/sales-orders/o1/set_deposit": { result: "o1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    await wrapper.get("[data-testid=deposit-total]").setValue("10.5");
    await wrapper.get("[data-testid=deposit-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1/set_deposit")).toHaveLength(0);
    expect(wrapper.get("[data-testid=deposit-form]").text()).toContain("整數");
    await wrapper.get("[data-testid=deposit-total]").setValue("10");
    await wrapper.get("[data-testid=deposit-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/sales/sales-orders/o1/set_deposit")[0])).toEqual({ total: 10 });
  });

  it("count: a single warehouse is preselected and there is no （預設倉庫） choice", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/warehouses": ONE_WH,
        "POST /api/v1/inventory/counts": { result: "c1" },
        "/api/v1/inventory/counts/c1": docOut("inv_count", "c1", { warehouse_id: "w1" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/counts/new");
    await settle();
    const select = wrapper.get("[data-testid=hdr-warehouse_id]");
    expect((select.element as HTMLSelectElement).value).toBe("w1");
    expect(wrapper.text()).not.toContain("預設倉庫");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/inventory/counts")[0]).warehouse_id).toBe("w1");
  });

  it("transfer hides the line warehouse; other docs label it by the header", async () => {
    stubApi(base("owner", { "/api/v1/inventory/warehouses": TWO_WH, "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { lines: [ITEM] }) }));
    const { wrapper, router } = await mountApp("/erp/inventory/transfers/new");
    await settle();
    expect(wrapper.find("[data-testid=line-warehouse-0]").exists()).toBe(false);
    await router.push("/erp/sales/orders/o1");
    await settle();
    expect(wrapper.get("[data-testid=line-warehouse-0]").text()).toContain("同表頭倉庫");
    expect(wrapper.get("[data-testid=hdr-warehouse_id]").text()).toContain("依客戶或公司的預設倉庫");
    expect(wrapper.text()).not.toContain("（預設倉庫）");
  });

  it("stock negatives are keyed by item, warehouse and lot and show the lot", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    stubApi(
      base("owner", {
        "/api/v1/inventory/balances?limit=50": { items: [], next_cursor: null },
        "/api/v1/inventory/pending": {
          negative: [
            { item_id: "i1", item_name: "牛奶", warehouse_id: "w1", warehouse_name: "總倉", lot_no: "L1", on_hand: "-1" },
            { item_id: "i1", item_name: "牛奶", warehouse_id: "w1", warehouse_name: "總倉", lot_no: "L2", on_hand: "-2" },
          ],
          expiring_lots: [],
          below_reorder: [],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/stock");
    await settle();
    const rows = wrapper.findAll("[data-testid=stock-negative]");
    expect(rows).toHaveLength(2);
    expect(rows[0].text()).toContain("批號 L1");
    expect(rows[1].text()).toContain("批號 L2");
    expect(warn.mock.calls.some((c) => String(c[0]).includes("Duplicate keys"))).toBe(false);
    warn.mockRestore();
  });

  it("store sale import shows a single worker banner", async () => {
    stubApi(retailBase({ "/api/health": health({ worker_ok: false }) }));
    const { wrapper } = await mountApp("/erp/retail/store-sales/import");
    await settle();
    expect(wrapper.find("[data-testid=import-wizard]").exists()).toBe(true);
    expect(wrapper.findAll("[data-testid=worker-paused]")).toHaveLength(1);
  });

  it("cost periods show the backend status label and the backdated negative help", async () => {
    stubApi(
      base("owner", {
        "/api/v1/costing/periods": [
          { yyyymm: "202610", status: "closed", status_label: "已結算（後端）" },
          { yyyymm: "202611", status: "open", status_label: "還沒結算（後端）" },
        ],
        "/api/v1/costing/periods/202611/checks": { drafts: [], negative: [{ item_id: "i1", item_name: "綠茶", warehouse_name: "總倉", on_hand: "-1" }], preconditions: [] },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await settle();
    const rows = wrapper.findAll("[data-testid=period-row]");
    expect(rows[0].text()).toContain("已結算（後端）");
    expect(rows[1].text()).toContain("還沒結算（後端）");
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=check-negative-backdated]").text()).toContain("作廢");
  });
});

describe("SP2A fix wave: master data", () => {
  const OPTIONS = { item_types: [{ value: "goods", label: "一般商品", stocked: true }, { value: "service", label: "服務或費用", stocked: false }], channel_kinds: [{ value: "shopee", label: "蝦皮（後端）" }, { value: "website", label: "官網（後端）" }] };

  it("item types and labels come from the backend; optional fields can be cleared", async () => {
    const item = {
      id: "i1", code: "P1", barcode: null, name: "牛奶", spec: "1L", category: "乳品", item_type: "semi", item_type_label: "半成品（後端）", replenish: null,
      stock_unit: "瓶", purchase_unit: "瓶", purchase_factor: 1, allow_fraction: false, tax_type: "taxable", sale_price_minor: 8000, wholesale_price_minor: 6000,
      lot_tracked: true, shelf_life_days: 14, safety_stock: "5", reorder_point: "10", default_supplier_id: "s1", row_version: 2, archived_at: null,
    };
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [item], next_cursor: null },
        "/api/v1/erp/options": OPTIONS,
        "/api/v1/purchasing/suppliers/s1": { id: "s1", name: "大和" },
        "PATCH /api/v1/inventory/items/i1": { result: "i1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    expect(wrapper.get("[data-testid=item-row]").text()).toContain("半成品（後端）");
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    const types = wrapper.get("[data-testid=item-field-item_type]").findAll("option").map((o) => o.text());
    expect(types).toEqual(["一般商品", "服務或費用"]);
    await wrapper.get(`[data-testid=item-edit-i1]`).trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=item-field-item_type]").text()).toContain("半成品（後端）");
    expect(wrapper.get("[data-testid=item-field-default_supplier_id]").text()).toContain("大和");
    for (const k of ["wholesale_price", "spec", "category", "shelf_life_days", "safety_stock"]) await wrapper.get(`[data-testid=item-field-${k}]`).setValue("");
    await wrapper.get("[data-testid=item-field-default_supplier_id]").setValue("");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(fetchMock, "/api/v1/inventory/items/i1", "PATCH")[0]);
    expect(body).toMatchObject({ wholesale_price_minor: null, spec: null, category: null, shelf_life_days: null, safety_stock: "0", reorder_point: "10", default_supplier_id: null });
    expect(body).not.toHaveProperty("item_type");
  });

  it("stock fields follow the backend stocked flag, not hard-coded item types", async () => {
    stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        // 「labour」不是寫死在前端的種類；沒有庫存與否完全看後端給的 stocked
        "/api/v1/erp/options": { item_types: [{ value: "goods", label: "一般商品", stocked: true }, { value: "labour", label: "工時（後端）", stocked: false }, { value: "service", label: "服務（後端）", stocked: true }], channel_kinds: [] },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(true);
    await wrapper.get("[data-testid=item-field-item_type]").setValue("labour");
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(false);
    await wrapper.get("[data-testid=item-field-item_type]").setValue("service");
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(true);
  });

  it("stock fields stay hidden and unsent until the options load", async () => {
    let release: () => void = () => undefined;
    const pending = hold(new Promise<void>((r) => (release = r)));
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        "/api/v1/erp/options": async () => {
          await pending;
          return json(200, { item_types: [{ value: "goods", label: "一般商品", stocked: true }], channel_kinds: [] });
        },
        "POST /api/v1/inventory/items": { result: "i9" },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=item-field-replenish]").exists()).toBe(false);
    await wrapper.get("[data-testid=item-field-name]").setValue("鋼料");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    const sent = bodyOf(callsTo(fetchMock, "/api/v1/inventory/items")[0]);
    for (const k of ["lot_tracked", "safety_stock", "reorder_point", "replenish", "shelf_life_days"]) expect(sent).not.toHaveProperty(k);
    release();
    await settle();
  });

  it("stock fields appear once the options load", async () => {
    let release: () => void = () => undefined;
    const pending = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        "/api/v1/erp/options": async () => {
          await pending;
          return json(200, { item_types: [{ value: "goods", label: "一般商品", stocked: true }], channel_kinds: [] });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(false);
    release();
    await settle();
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(true);
  });

  it("channel kinds come from the backend and the default warehouse is saved", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/channel-accounts": { items: [{ id: "ch1", kind: "shopee", kind_label: "蝦皮（後端）", display_name: "旗艦店", external_shop_id: "123", default_warehouse_id: "w2", row_version: 1, archived_at: null }], next_cursor: null },
        "/api/v1/erp/options": OPTIONS,
        "/api/v1/inventory/warehouses": TWO_WH,
        "POST /api/v1/sales/channel-accounts": { result: "ch2" },
      }),
    );
    const { wrapper } = await mountApp("/erp/channel-accounts");
    await settle();
    expect(wrapper.get("[data-testid=channel-row]").text()).toContain("蝦皮（後端）");
    expect(wrapper.get("[data-testid=channel-row]").text()).toContain("出貨倉 門市");
    await wrapper.get("[data-testid=channel-create]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=channel-field-kind]").findAll("option").map((o) => o.text())).toEqual(["蝦皮（後端）", "官網（後端）"]);
    await wrapper.get("[data-testid=channel-field-kind]").setValue("website");
    await wrapper.get("[data-testid=channel-field-display_name]").setValue("官網");
    await wrapper.get("[data-testid=channel-field-default_warehouse_id]").setValue("w1");
    await wrapper.get("[data-testid=channel-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/sales/channel-accounts")[0])).toEqual({ kind: "website", display_name: "官網", external_shop_id: null, default_warehouse_id: "w1" });
  });
  it("editing other item fields does not resend an unchanged default supplier", async () => {
    const item = {
      id: "i1", code: "P1", barcode: null, name: "牛奶", spec: null, category: null, item_type: "goods", item_type_label: "一般商品", replenish: null,
      stock_unit: "瓶", purchase_unit: "瓶", purchase_factor: 1, allow_fraction: false, tax_type: "taxable", sale_price_minor: 8000, wholesale_price_minor: null,
      lot_tracked: false, shelf_life_days: null, safety_stock: "0", reorder_point: "0", default_supplier_id: "s-archived", row_version: 2, archived_at: null,
    };
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [item], next_cursor: null },
        "/api/v1/erp/options": OPTIONS,
        "/api/v1/purchasing/suppliers/s-archived": { id: "s-archived", name: "已封存供應商" },
        "PATCH /api/v1/inventory/items/i1": { result: "i1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    await wrapper.get("[data-testid=item-edit-i1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=item-field-sale_price]").setValue("90");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    const body = bodyOf(callsTo(fetchMock, "/api/v1/inventory/items/i1", "PATCH")[0]);
    expect(body).toMatchObject({ sale_price_minor: 9000 });
    expect(body).not.toHaveProperty("default_supplier_id");
  });

  it("renaming a channel does not resend an unchanged default warehouse; clearing it sends null", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/channel-accounts": { items: [{ id: "ch1", kind: "shopee", kind_label: "蝦皮（後端）", display_name: "旗艦店", external_shop_id: "123", default_warehouse_id: "w-archived", row_version: 1, archived_at: null }], next_cursor: null },
        "/api/v1/erp/options": OPTIONS,
        "/api/v1/inventory/warehouses": TWO_WH,
        "PATCH /api/v1/sales/channel-accounts/ch1": { result: "ch1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/channel-accounts");
    await settle();
    await wrapper.get("[data-testid=channel-edit-ch1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=channel-field-display_name]").setValue("旗艦店二號");
    await wrapper.get("[data-testid=channel-form]").trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, "/api/v1/sales/channel-accounts/ch1", "PATCH");
    expect(bodyOf(calls[0])).toEqual({ display_name: "旗艦店二號", external_shop_id: "123" });
    await wrapper.get("[data-testid=channel-edit-ch1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=channel-field-default_warehouse_id]").setValue("");
    await wrapper.get("[data-testid=channel-form]").trigger("submit");
    await settle();
    const again = callsTo(fetchMock, "/api/v1/sales/channel-accounts/ch1", "PATCH");
    expect(bodyOf(again[again.length - 1])).toMatchObject({ default_warehouse_id: null });
  });
});

describe("SP2A fix wave: alignment with the backend", () => {
  it("post-response warnings stay visible after the detail reload", async () => {
    let posted = false;
    stubApi(
      base("owner", {
        "/api/v1/sales/shipments/s1": () => json(200, docOut("sal_shipment", "s1", { status: posted ? "posted" : "draft", warnings: [], lines: [ITEM], next_action: posted ? null : { verb: "post", label: "確認出貨" } })),
        "POST /api/v1/sales/shipments/s1/post": () => {
          posted = true;
          return json(200, { result: "s1", warnings: [{ code: "month_end_negative", label: "總倉的『綠茶』在 10 月底的庫存會是 -2 個。" }] });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments/s1");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-status]").text()).toBe("posted");
    expect(wrapper.get("[data-testid=doc-warnings]").text()).toContain("10 月底的庫存會是 -2 個");
  });

  it("void button follows void.allowed from the backend", async () => {
    stubApi(base("owner", { "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "confirmed", lines: [ITEM], void: { allowed: false, reason: null, alternative: null }, secondary_actions: [] }) }));
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.find("[data-testid=doc-void]").exists()).toBe(false);
  });

  it("cost preview shows the warning label", async () => {
    stubApi(
      base("owner", {
        "/api/v1/costing/periods": [{ yyyymm: "202611", status: "open", status_label: "未結算" }],
        "/api/v1/costing/periods/202611/checks": { drafts: [], negative: [], preconditions: [] },
        "/api/v1/costing/periods/202611/preview": { items: [{ item_id: "i1", code: "P1", name: "綠茶", avg_unit_cost: "1100", warning: { code: "negative_avg_cost", label: "平均成本是負數，請檢查進貨單價" } }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/costing/close");
    await settle();
    await wrapper.get("[data-testid=start-202611]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=cost-next]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=preview-warning]").text()).toBe("平均成本是負數，請檢查進貨單價");
    expect(wrapper.text()).not.toContain("negative_avg_cost");
  });

  it("ledger by item type lists one opening per item; type options come from the backend ledger_item_types", async () => {
    stubApi(
      base("owner", {
        "/api/v1/erp/options": {
          item_types: [{ value: "goods", label: "一般商品" }, { value: "bundle", label: "組合商品" }, { value: "material", label: "原料（後端）" }],
          ledger_item_types: [{ value: "goods", label: "一般商品" }, { value: "material", label: "原料（後端）" }],
          channel_kinds: [],
        },
        "/api/v1/inventory/ledger?item_type=goods&format=json": {
          rows: [],
          opening_qty: null,
          openings: [
            { item_id: "i1", item_code: "P1", item_name: "綠茶", opening_qty: "5" },
            { item_id: "i2", item_code: "P2", item_name: "紅茶", opening_qty: "3" },
          ],
          item: null,
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/inventory/ledger?item_type=goods");
    await settle();
    const types = wrapper.findAll("select option").map((o) => o.text());
    expect(types).toContain("原料（後端）");
    expect(types).not.toContain("組合商品");
    const openings = wrapper.findAll("[data-testid=ledger-opening]");
    expect(openings.map((o) => o.text())).toEqual(["期初結存　P1 綠茶5", "期初結存　P2 紅茶3"]);
  });
});
