import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut, err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { docPath } from "../src/modules/shared/production/routes";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const QL = [{ id: "ql1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000 }];

describe("erp sales pages", () => {
  it("quote accept then to order", async () => {
    let status = "sent";
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": () =>
          json(
            200,
            docOut("sal_quote", "q1", {
              status,
              customer_id: "c1",
              lines: QL,
              next_action: status === "sent" ? { verb: "accept", label: "客戶接受報價" } : { verb: "to_order", label: "轉訂單" },
            }),
          ),
        "POST /api/v1/sales/quotes/q1/accept": () => {
          status = "accepted";
          return json(200, { result: "q1" });
        },
        "POST /api/v1/sales/quotes/q1/to_order": { result: "o1" },
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "draft", lines: QL }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    const [accept] = callsTo(fetchMock, "/api/v1/sales/quotes/q1/accept");
    expect(header(accept, "If-Match-Record")).toBe("3");
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("轉訂單");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/quotes/q1/to_order")).toHaveLength(1);
    expect(router.currentRoute.value.path).toBe("/erp/sales/orders/o1");
  });

  it("payment terms on quote and order come from erp options", async () => {
    // SP6 T7 m-7：付款方式的名稱照後端 `/erp/options` 的 `payment_terms`，前端不另存
    stubApi(
      base("owner", {
        "/api/v1/erp/options": { payment_terms: [{ value: "cash", label: "現結（後端）" }, { value: "monthly", label: "月結（後端）" }] },
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", { status: "draft", customer_id: "c1", lines: QL }),
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", { status: "draft", customer_id: "c1", lines: QL }),
      }),
    );
    const labels = (w: { get: (s: string) => { findAll: (s: string) => { text: () => string; attributes: (n: string) => string | undefined }[] } }) =>
      w.get("[data-testid=hdr-payment_terms]").findAll("option").filter((o) => o.attributes("value")).map((o) => o.text());
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    expect(labels(wrapper)).toEqual(["現結（後端）", "月結（後端）"]);
    await router.push("/erp/sales/orders/o1");
    await settle();
    expect(labels(wrapper)).toEqual(["現結（後端）", "月結（後端）"]);
  });

  it("quote expired shows extend option", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", {
          status: "sent",
          valid_until: "2026-10-31",
          lines: QL,
          next_action: { verb: "accept", label: "客戶接受報價" },
        }),
        "POST /api/v1/sales/quotes/q1/accept": err(409, "quote_expired", "這張報價已經過了有效期限。"),
        "POST /api/v1/sales/quotes/q1/revise": { result: "q2" },
        "/api/v1/sales/quotes/q2": docOut("sal_quote", "q2", { status: "draft", lines: QL }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/quotes/q1");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    const box = wrapper.get("[data-testid=quote-expired]");
    expect(box.text()).toContain("另存新版");
    expect(box.text()).toContain("延長");
    await wrapper.get("[data-testid=verb-revise]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/quotes/q1/revise")).toHaveLength(1);
    expect(router.currentRoute.value.path).toBe("/erp/sales/quotes/q2");
  });

  it("suggest deal lost prompt", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", {
          status: "declined",
          deal_id: "d1",
          deal_row_version: 4,
          suggest_deal_lost: true,
          lines: QL,
        }),
        "PATCH /api/v1/crm/deals/d1": { result: "d1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/quotes/q1");
    expect(wrapper.get("[data-testid=deal-lost-prompt]").text()).toContain("未成交");
    expect(callsTo(fetchMock, "/api/v1/crm/deals/d1", "PATCH")).toHaveLength(0);
    // 失單一定要有原因
    await wrapper.get("[data-testid=deal-lost-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/crm/deals/d1", "PATCH")).toHaveLength(0);
    await wrapper.get("[data-testid=deal-lost-reason]").setValue("客戶預算不足");
    await wrapper.get("[data-testid=deal-lost-confirm]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/crm/deals/d1", "PATCH");
    expect(bodyOf(patch)).toEqual({ status: "lost", lost_reason: "客戶預算不足" });
    expect(header(patch, "If-Match-Record")).toBe("4");
    expect(wrapper.find("[data-testid=deal-lost-prompt]").exists()).toBe(false);
  });

  it("shipment void blocked shows return button", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/shipments/s1": docOut("sal_shipment", "s1", {
          status: "posted",
          lines: [{ id: "sl1", item_id: "i1", item_name: "綠茶", qty: "3", unit_price_minor: 5000 }],
          void: {
            allowed: false,
            reason: "這張出貨單已經開了發票 AB12345678，不能作廢。要退貨請開銷貨退回單。",
            alternative: { kind: "sal_return", label: "開銷貨退回" },
          },
        }),
        "POST /api/v1/sales/returns": { result: "r1" },
        "/api/v1/sales/returns/r1": docOut("sal_return", "r1", { status: "draft", shipment_id: "s1", lines: [] }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/shipments/s1");
    expect(wrapper.find("[data-testid=doc-void]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=void-panel]").text()).toContain("AB12345678");
    await wrapper.get("[data-testid=void-alternative]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/sales/returns");
    expect(bodyOf(post)).toMatchObject({ source_kind: "sal_shipment", source_id: "s1", shipment_id: "s1" });
    expect(router.currentRoute.value.path).toBe("/erp/sales/returns/r1");
  });

  it("return limits qty to shipped minus returned", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/sales/returns/r1": docOut("sal_return", "r1", {
          shipment_id: "s1",
          disposition: "restock",
          lines: [{ id: "rl1", shipment_line_id: "sl1", item_id: "i1", item_name: "綠茶", qty: "1", shipped_qty: "3", returned_qty: "1" }],
          next_action: { verb: "post", label: "過帳退回" },
        }),
        "PATCH /api/v1/sales/returns/r1": { result: "r1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/returns/r1");
    expect(wrapper.get("[data-testid=return-limit-0]").text()).toContain("最多可退 2");
    await wrapper.get("[data-testid=line-qty-0]").setValue("3");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/sales/returns/r1", "PATCH")).toHaveLength(0);
    expect(wrapper.get("[data-testid=doc-error]").text()).toContain("最多可退 2");
    await wrapper.get("[data-testid=line-qty-0]").setValue("2");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/sales/returns/r1", "PATCH");
    const body = bodyOf(patch) as { lines: Record<string, unknown>[]; disposition: string };
    expect(body.lines[0]).toMatchObject({ shipment_line_id: "sl1", qty: "2" });
    expect(body.disposition).toBe("restock");
  });

  it("flow bar shows quote order shipment invoice", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", {
          status: "partially_shipped",
          status_label: "部分出貨",
          lines: QL,
          flow: [
            { kind: "sal_quote", id: "q1", doc_no: null, label: "報價", state: "done", progress: null },
            { kind: "sal_order", id: "o1", doc_no: null, label: "訂單", state: "done", progress: null },
            { kind: "sal_shipment", id: "s1", doc_no: null, label: "出貨", state: "partial", progress: "2/3" },
            { kind: "invoice", id: null, doc_no: null, label: "發票", state: "pending", progress: "待開立" },
          ],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/orders/o1");
    const text = wrapper.get(".erp-flow").text().replace(/\s+/g, " ");
    expect(text).toContain("報價 ✓");
    expect(text).toContain("訂單 ✓");
    expect(text).toContain("出貨 2/3");
    expect(text).toContain("發票 待開立");
    expect(wrapper.get("[data-testid=doc-status]").text()).toBe("部分出貨");
    expect(wrapper.find(".erp-flow a[href='/erp/sales/quotes/q1']").exists()).toBe(true);
  });

  it("cost and margin shown only when present", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/sales-orders/o1": docOut("sal_order", "o1", {
          status: "confirmed",
          net: 100,
          tax: 5,
          total: 105,
          total_cost_minor: 6000,
          gross_margin_minor: 4000,
          lines: [{ id: "l1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000, cost_minor: 6000 }],
        }),
        "/api/v1/sales/sales-orders/o2": docOut("sal_order", "o2", {
          status: "confirmed",
          net: 100,
          tax: 5,
          total: 105,
          lines: [{ id: "l1", item_id: "i1", item_name: "綠茶", qty: "2", unit_price_minor: 5000 }],
        }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/sales/orders/o1");
    expect(wrapper.get("[data-testid=doc-total]").text()).toContain("105");
    expect(wrapper.get("[data-testid=doc-margin]").text()).toContain("40.00");
    expect(wrapper.get("[data-testid=doc-cost]").text()).toContain("60.00");
    await router.push("/erp/sales/orders/o2");
    await settle();
    expect(wrapper.find("[data-testid=doc-margin]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=doc-cost]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=doc-total]").text()).toContain("105");
  });

  it("doc list shows status labels and doc paths are registered", async () => {
    stubApi(
      base("owner", {
        "/api/v1/sales/shipments?limit=50": {
          items: [
            { id: "s1", doc_no: "SH-202611-0001", doc_date: "2026-11-05", status: "partially_shipped", status_label: "部分出貨", party_name: "好客", total: 105, row_version: 1 },
            { id: "s2", doc_no: "SH-202611-0002", doc_date: "2026-11-05", status: "shipped", status_label: "已全數出貨", party_name: null, total: 5, row_version: 1 },
          ],
          next_cursor: null,
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/shipments");
    const rows = wrapper.findAll("[data-testid=doc-row]");
    expect(rows[0].text()).toContain("部分出貨");
    expect(rows[0].text()).not.toContain("partially_shipped");
    expect(rows[1].text()).toContain("已全數出貨");
    for (const kind of ["inv_opening", "inv_transfer", "inv_adjust", "inv_count", "pur_order", "pur_receipt", "pur_return", "sal_quote", "sal_order", "sal_shipment", "sal_return"]) {
      expect(docPath(kind, "x"), kind).not.toBeNull();
    }
  });

  it("quote print page calls window.print", async () => {
    const print = vi.fn();
    vi.stubGlobal("print", print);
    stubApi(
      base("owner", {
        "/api/v1/sales/quotes/q1": docOut("sal_quote", "q1", {
          status: "sent",
          customer_name: "好客商行",
          valid_until: "2026-12-01",
          net: 100,
          tax: 5,
          total: 105,
          lines: [{ id: "l1", item_id: "i1", item_code: "P000001", item_name: "綠茶", qty: "2", unit_price_minor: 5000 }],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/sales/quotes/q1/print");
    const text = wrapper.get("[data-testid=quote-print]").text();
    expect(text).toContain("統一編號");
    expect(text).toContain("04595257");
    expect(text).toContain("綠茶");
    expect(text).toContain("105");
    await wrapper.get("[data-testid=quote-print-button]").trigger("click");
    expect(print).toHaveBeenCalledOnce();
  });
});
