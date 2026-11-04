import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { docOut, err } from "./erpDocHarness";
import { batchOut, installXhr, json, retailBase, uploadFile } from "./erpRetailHarness";

beforeEach(() => {
  resetClient();
  installXhr();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const EMPTY = { items: [], next_cursor: null };

describe("erp retail pages", () => {
  it("store sale result lists negative stock items", async () => {
    let committed = false;
    stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () =>
          json(200, committed ? batchOut({ status: "committed", result: { store_sale_ids: ["s1", "s2"], negative_items: [{ item: "茉莉綠茶", warehouse: "中山店", after: "-2" }] }, notices: ["這份檔案沒有逐張發票資料，請另外用『外部發票登錄』上傳收銀機的發票檔。"] }) : batchOut()),
        "POST /api/v1/imports/batches/b1/confirm": () => {
          committed = true;
          return json(200, { result: "s1" });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/retail/store-sales/import");
    await uploadFile(wrapper, "b1");
    await settle();
    await wrapper.get("[data-testid=import-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=import-result]").text()).toContain("已建立 2 張門市銷售單");
    const neg = wrapper.get("[data-testid=negative-items]").text();
    expect(neg).toContain("茉莉綠茶");
    expect(neg).toContain("中山店");
    expect(neg).toContain("-2");
    expect(wrapper.get("[data-testid=result-notice]").text()).toContain("外部發票登錄");
  });

  it("sample csv downloads through fetch with the company header", async () => {
    const fetchMock = stubApi(retailBase({ "/api/v1/retail/store-sales/sample.csv": () => new Response("日期", { status: 200 }) }));
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const { wrapper } = await mountApp("/erp/retail/store-sales/import");
    expect(wrapper.find("a[download]").exists()).toBe(false);
    await wrapper.get("[data-testid=import-sample]").trigger("click");
    await settle();
    const call = fetchMock.mock.calls.find((c) => c[0] === "/api/v1/retail/store-sales/sample.csv");
    expect(new Headers((call![1] as RequestInit).headers).get("X-Company-Id")).toBeTruthy();
  });

  it("worker banner shows before a store is picked", async () => {
    stubApi(retailBase({ "/api/health": { name: "erpcrm", simulation: false, mode: "production", deployment: "cloud", worker_ok: false }, "/api/v1/inventory/warehouses": { items: [] } }));
    const { wrapper } = await mountApp("/erp/retail/store-sales/import");
    expect(wrapper.find("[data-testid=worker-paused]").exists()).toBe(true);
  });

  it("store import asks for a store warehouse first", async () => {
    stubApi(retailBase({ "/api/v1/inventory/warehouses": { items: [{ id: "w9", code: "W9", name: "總倉", kind: "warehouse", nettable: true, archived_at: null }] } }));
    const { wrapper } = await mountApp("/erp/retail/store-sales/import");
    expect(wrapper.get("[data-testid=no-store]").text()).toContain("門市");
    expect(wrapper.find("[data-testid=import-wizard]").exists()).toBe(false);
  });

  it("member phone duplicate message", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/retail/members?limit=50": EMPTY,
        "POST /api/v1/retail/members": err(409, "phone_taken", "phone taken"),
      }),
    );
    const { wrapper } = await mountApp("/erp/retail/members");
    await wrapper.get("[data-testid=member-create]").trigger("click");
    await wrapper.get("[data-testid=member-field-name]").setValue("王小明");
    await wrapper.get("[data-testid=member-field-phone]").setValue("0912-345-678");
    await wrapper.get("[data-testid=member-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/retail/members")[0])).toMatchObject({ name: "王小明", phone: "0912-345-678" });
    const msg = wrapper.get("[data-testid=member-error]").text();
    expect(msg).toContain("這支手機號碼已經登記給另一位會員");
    expect(msg).not.toContain("phone_taken");
  });

  it("member edit sends record version and history lists docs", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/retail/members?limit=50": { items: [{ id: "m1", member_no: "M000001", name: "王小明", phone: "0912345678", email: null, birthday: null, joined_on: "2026-11-01", notes: null, archived_at: null, row_version: 4 }], next_cursor: null },
        "PATCH /api/v1/retail/members/m1": { result: "m1" },
        "/api/v1/retail/members/m1/history": { items: [{ kind: "rtl_store_sale", doc_id: "s1", doc_no: "RS-202611-0001", kind_label: "門市銷售", doc_date: "2026-11-04", item_name: "茉莉綠茶", qty: "2" }] },
      }),
    );
    const { wrapper } = await mountApp("/erp/retail/members");
    await wrapper.get("[data-testid=member-history-m1]").trigger("click");
    await settle();
    const h = wrapper.get("[data-testid=member-history]");
    expect(h.text()).toContain("茉莉綠茶");
    expect(h.text()).toContain("門市銷售");
    expect(h.get("a").attributes("href")).toBe("/erp/retail/store-sales/s1");
    await wrapper.findAll("button").find((b) => b.text() === "修改")!.trigger("click");
    await wrapper.get("[data-testid=member-field-name]").setValue("王大明");
    await wrapper.get("[data-testid=member-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/retail/members/m1", "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("4");
    expect(bodyOf(patch).name).toBe("王大明");
  });

  it("price rule form special price vs qty discount", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/retail/price-rules?limit=50": EMPTY,
        "POST /api/v1/retail/price-rules": { result: "r1" },
        "POST /api/v1/inventory/items/match": { matches: { P000001: { item_id: "i1", item_type: "goods", tax_type: "taxable", archived: false } } },
      }),
    );
    const { wrapper } = await mountApp("/erp/retail/price-rules");
    await wrapper.get("[data-testid=rule-create]").trigger("click");
    // 特價：有價格欄位，沒有買滿幾件
    expect(wrapper.find("[data-testid=rule-price]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=rule-min-qty]").exists()).toBe(false);
    await wrapper.get("[data-testid=rule-label]").setValue("週年慶特價");
    await wrapper.get("[data-testid=rule-price]").setValue("89.5");
    await wrapper.get("[data-testid=rule-starts]").setValue("2026-11-01");
    await wrapper.get("[data-testid=rule-form]").trigger("submit");
    await settle();
    expect(wrapper.get("[data-testid=rule-error]").text()).toContain("選擇要套用的商品");
    const input = wrapper.get("[data-testid=picker-input]");
    await input.setValue("P000001");
    await input.trigger("keydown", { key: "Enter" });
    await settle();
    await wrapper.get("[data-testid=rule-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/retail/price-rules")[0])).toEqual({
      kind: "special_price", label: "週年慶特價", starts_on: "2026-11-01", ends_on: null, item_id: "i1", price_minor: 8950, price_includes_tax: true,
    });
    // 數量折扣：改填買滿幾件與折扣，可以用分類
    await wrapper.get("[data-testid=rule-create]").trigger("click");
    await wrapper.get("[data-testid=rule-kind]").setValue("qty_discount");
    expect(wrapper.find("[data-testid=rule-price]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=rule-min-qty]").exists()).toBe(true);
    await wrapper.get("[data-testid=rule-label]").setValue("買三件 9 折");
    await wrapper.get("[data-testid=rule-scope]").setValue("category");
    await wrapper.get("[data-testid=rule-category]").setValue("飲料");
    await wrapper.get("[data-testid=rule-min-qty]").setValue("3");
    await wrapper.get("[data-testid=rule-discount-pct]").setValue("10");
    await wrapper.get("[data-testid=rule-form]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/retail/price-rules")[1])).toEqual({
      kind: "qty_discount", label: "買三件 9 折", starts_on: null, ends_on: null, category: "飲料", min_qty: "3", discount_pct: "10",
    });
  });

  it("store sale detail shows lines and can be voided with a reason", async () => {
    let status = "posted";
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/retail/store-sales/s1": () =>
          json(200, docOut("rtl_store_sale", "s1", {
            status,
            warehouse_name: "中山店",
            business_date: "2026-11-04",
            invoices_registered: false,
            payments: { cash: "100", card: "50", other: "0" },
            lines: [{ item_name: "茉莉綠茶", qty: "2", amount: "100", invoice_no: "AB12345678", payment: "cash", payment_label: "現金" }],
          })),
        "POST /api/v1/retail/store-sales/s1/void": () => {
          status = "voided";
          return json(200, { result: "s1" });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/retail/store-sales/s1");
    expect(wrapper.get("[data-testid=sale-lines]").text()).toContain("茉莉綠茶");
    expect(wrapper.get("[data-testid=sale-payments]").text()).toContain("現金 100");
    expect(wrapper.get("[data-testid=sale-invoices]").text()).toContain("外部發票登錄");
    await wrapper.get("[data-testid=doc-void]").trigger("click");
    await wrapper.get("[data-testid=void-reason]").setValue("匯入錯誤的檔案");
    await wrapper.get("[data-testid=void-confirm]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/retail/store-sales/s1/void")[0])).toEqual({ reason: "匯入錯誤的檔案" });
  });
});
