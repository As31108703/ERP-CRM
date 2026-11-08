import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut, err } from "./erpDocHarness";
import { C1, MFG_MODULES, roleView } from "./prodHarness";
import { ERP_NAV, erpNavGroups } from "../src/modules/shared/production/routes";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const WO = "/api/v1/manufacturing/work-orders";

function mfg(over: Record<string, unknown> = {}) {
  return base("owner", { "/api/v1/workspace/view": roleView("owner", C1, "csrf-view", MFG_MODULES), ...over });
}

function sequence(...bodies: unknown[]) {
  let n = 0;
  return () => new Response(JSON.stringify(bodies[Math.min(n++, bodies.length - 1)]), { status: 200, headers: { "Content-Type": "application/json" } });
}

function material(over: Record<string, unknown> = {}) {
  return {
    id: "m1",
    line_no: 1,
    item_id: "i-x",
    item_code: "X001",
    item_name: "鋼料",
    unit: "公斤",
    line_qty: "2",
    base_qty: "1",
    scrap_pct: "0",
    backflush: false,
    required_qty: "20",
    issued_qty: "0",
    returned_qty: "0",
    sent_qty: "0",
    notes: null,
    ...over,
  };
}

function workOrder(over: Record<string, unknown> = {}) {
  return docOut("mfg_work_order", "w1", {
    doc_no: "WO-202611-0001",
    status_label: "草稿",
    item_id: "i-f",
    item_code: "F001",
    item_name: "支架",
    planned_qty: "10",
    completed_qty: "0",
    planned_start: "2026-11-10",
    planned_end: "2026-11-12",
    issue_warehouse_id: "wh1",
    fg_warehouse_id: "wh1",
    subcontract: false,
    supplier_id: null,
    subcontract_unit_price_minor: null,
    materials: [material()],
    create_actions: [],
    secondary_actions: [],
    next_action: { verb: "release", label: "下達工單" },
    ...over,
  });
}

describe("erp manufacturing work order pages", () => {
  it("draft materials editable then locked after release", async () => {
    const released = workOrder({
      status: "released",
      status_label: "已下達",
      row_version: 5,
      next_action: null,
      create_actions: [{ kind: "mfg_issue", label: "領料" }],
      materials: [material({ line_qty: "3", backflush: true, required_qty: "30", issued_qty: "12", returned_qty: "2" })],
    });
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: sequence(workOrder(), workOrder({ row_version: 4, materials: [material({ line_qty: "3", backflush: true, required_qty: "30" })] }), released),
        [`PATCH ${WO}/w1`]: { result: "w1" },
        [`POST ${WO}/w1/release`]: { result: "w1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect((wrapper.get("[data-testid=mat-line_qty-0]").element as HTMLInputElement).value).toBe("2");
    await wrapper.get("[data-testid=mat-line_qty-0]").setValue("3");
    await wrapper.get("[data-testid=mat-backflush-0]").setValue(true);
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("下達工單");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    // 有未儲存的用料先儲存，再以新的 row_version 下達
    const [patch] = callsTo(fetchMock, `${WO}/w1`, "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("3");
    expect(bodyOf(patch).materials).toEqual([{ item_id: "i-x", line_qty: "3", base_qty: "1", scrap_pct: "0", backflush: true }]);
    const [release] = callsTo(fetchMock, `${WO}/w1/release`);
    expect(header(release, "If-Match-Record")).toBe("4");
    // 下達後用料唯讀，顯示應領／已領／已退
    expect(wrapper.find("[data-testid=mat-line_qty-0]").exists()).toBe(false);
    const table = wrapper.get("[data-testid=wo-materials]").text();
    expect(table).toContain("應領");
    expect(table).toContain("已領");
    expect(table).toContain("已退");
    expect(table).not.toContain("已發料到協力廠");
    expect(wrapper.get("[data-testid=mat-required-0]").text()).toBe("30");
    expect(wrapper.get("[data-testid=mat-issued-0]").text()).toBe("12");
    expect(wrapper.get("[data-testid=mat-returned-0]").text()).toBe("2");
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("領料");
  });

  it("primary action is fg receipt for backflush work order", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: workOrder({
          status: "in_progress",
          status_label: "生產中",
          next_action: null,
          materials: [material({ backflush: true })],
          create_actions: [
            { kind: "mfg_fg_receipt", label: "完工入庫" },
            { kind: "mfg_material_return", label: "退料" },
          ],
        }),
        "POST /api/v1/manufacturing/fg-receipts": { result: "f1" },
        "/api/v1/manufacturing/fg-receipts/f1": docOut("mfg_fg_receipt", "f1", { work_order_id: "w1", qty: "10", next_action: { verb: "post", label: "確認完工入庫" } }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("完工入庫");
    expect(wrapper.get("[data-testid=create-mfg_material_return]").text()).toBe("退料");
    expect(wrapper.find("[data-testid=create-mfg_fg_receipt]").exists()).toBe(false);
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/manufacturing/fg-receipts");
    expect(bodyOf(post)).toEqual({ source_kind: "mfg_work_order", source_id: "w1" });
    expect(router.currentRoute.value.path).toBe("/erp/manufacturing/fg-receipts/f1");
  });

  it("unknown create kind stays the primary button but is disabled", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: workOrder({
          status: "in_progress",
          status_label: "生產中",
          next_action: null,
          create_actions: [
            { kind: "mfg_future_doc", label: "未來的單據" },
            { kind: "mfg_fg_receipt", label: "完工入庫" },
            { kind: "mfg_other_future", label: "另一種新單據" },
          ],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    // 主要按鈕是後端清單的第一個，不會被下一個認得的動作頂替
    const primary = wrapper.get("[data-testid=doc-primary]");
    expect(primary.text()).toBe("未來的單據");
    expect((primary.element as HTMLButtonElement).disabled).toBe(true);
    expect(primary.attributes("title")).toContain("還不能建立這種單據");
    expect((wrapper.get("[data-testid=create-mfg_fg_receipt]").element as HTMLButtonElement).disabled).toBe(false);
    // 不認得的次要動作也照樣顯示，只是停用
    const other = wrapper.get("[data-testid=create-mfg_other_future]");
    expect(other.text()).toBe("另一種新單據");
    expect((other.element as HTMLButtonElement).disabled).toBe(true);
    await primary.trigger("click");
    await settle();
    expect(fetchMock.mock.calls.some((c) => ((c[1] as RequestInit | undefined)?.method ?? "GET") === "POST")).toBe(false);
  });

  it("subcontract fields and fee default", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: workOrder(),
        [`PATCH ${WO}/w1`]: { result: "w1" },
        "/api/v1/manufacturing/fg-receipts/f1": docOut("mfg_fg_receipt", "f1", {
          doc_no: "FG-202611-0001",
          work_order_id: "w2",
          qty: "4",
          labor_hours: null,
          fee_net: null,
          next_action: { verb: "post", label: "確認完工入庫" },
        }),
        [`${WO}/w2`]: workOrder({ id: "w2", status: "released", subcontract: true, supplier_id: "s1", supplier_name: "精工電鍍", subcontract_unit_price_minor: 12500 }),
        "PATCH /api/v1/manufacturing/fg-receipts/f1": { result: "f1" },
        "/api/v1/erp/options": { item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [{ value: "taxable", label: "應稅（後端）" }, { value: "zero_rated", label: "零稅率（後端）" }] },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect(wrapper.find("[data-testid=hdr-supplier_id]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=hdr-subcontract_unit_price_minor]").exists()).toBe(false);
    await wrapper.get("[data-testid=hdr-subcontract]").setValue(true);
    expect(wrapper.find("[data-testid=hdr-supplier_id]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=hdr-subcontract_unit_price_minor]").exists()).toBe(true);
    // 供應商不選時用主件的預設供應商（後端決定），前端不擋
    expect(wrapper.get("[data-testid=hdr-supplier_id] option").text()).toBe("（商品的預設供應商）");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=doc-error]").exists()).toBe(false);
    const [woPatch] = callsTo(fetchMock, `${WO}/w1`, "PATCH");
    expect(bodyOf(woPatch)).toMatchObject({ subcontract: true });
    expect(bodyOf(woPatch)).not.toHaveProperty("supplier_id");

    // 委外工單的完工入庫：建議加工費 round(數量 × 加工單價 ÷ 100) 元只顯示為提示，按「帶入」才填進欄位
    await router.push("/erp/manufacturing/fg-receipts/f1");
    await settle();
    const fee = () => wrapper.get("[data-testid=fg-fee-net]").element as HTMLInputElement;
    expect(fee().value).toBe("");
    expect(fee().placeholder).toBe("500");
    await wrapper.get("[data-testid=hdr-qty]").setValue("6");
    expect(fee().placeholder).toBe("750");
    await wrapper.get("[data-testid=fg-fee-default]").trigger("click");
    expect(fee().value).toBe("750");
    // 稅別的選項與名稱來自後端 `/erp/options` 的 `tax_types`
    expect(wrapper.findAll("[data-testid=fg-fee-tax-type] option").map((o) => o.text())).toEqual(["應稅（後端）", "零稅率（後端）"]);
    await wrapper.get("[data-testid=fg-invoice-no]").setValue("ab123");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-error]").text()).toContain("2 個大寫英文字母加 8 位數字");
    await wrapper.get("[data-testid=fg-invoice-no]").setValue("AB12345678");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/manufacturing/fg-receipts/f1", "PATCH");
    expect(bodyOf(patch)).toMatchObject({ qty: "6", fee_net: 750, fee_tax_type: "taxable", supplier_invoice_no: "AB12345678" });
  });

  function subcontractFg(fg: Record<string, unknown> = {}, view: Record<string, unknown> | null = null) {
    const over: Record<string, unknown> = {
      "/api/v1/manufacturing/fg-receipts/f1": docOut("mfg_fg_receipt", "f1", {
        doc_no: "FG-202611-0001",
        work_order_id: "w2",
        qty: "4",
        labor_hours: null,
        fee_net: null,
        next_action: { verb: "post", label: "確認完工入庫" },
        ...fg,
      }),
      [`${WO}/w2`]: workOrder({ id: "w2", status: "released", subcontract: true, supplier_id: "s1", supplier_name: "精工電鍍", subcontract_unit_price_minor: 12500 }),
      "PATCH /api/v1/manufacturing/fg-receipts/f1": { result: "f1" },
    };
    if (view) over["/api/v1/workspace/view"] = view;
    return stubApi(mfg(over));
  }

  it("fg receipt sends no fee keys when the fee section is untouched", async () => {
    const fetchMock = subcontractFg();
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    await wrapper.get("[data-testid=hdr-labor_hours]").setValue("2");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/manufacturing/fg-receipts/f1", "PATCH");
    const body = bodyOf(patch) as Record<string, unknown>;
    expect(body.labor_hours).toBe("2");
    for (const key of ["fee_net", "fee_tax_type", "supplier_invoice_no", "supplier_invoice_date"]) expect(key in body).toBe(false);
  });

  it("fg receipt clearing a saved fee sends null", async () => {
    const fetchMock = subcontractFg({ fee_net: 500, fee_tax_type: "taxable", fee_tax: 25, fee_total: 525, supplier_invoice_no: "AB12345678" });
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    expect((wrapper.get("[data-testid=fg-fee-net]").element as HTMLInputElement).value).toBe("500");
    await wrapper.get("[data-testid=fg-fee-net]").setValue("");
    await wrapper.get("[data-testid=fg-invoice-no]").setValue("");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/manufacturing/fg-receipts/f1", "PATCH");
    expect(bodyOf(patch)).toMatchObject({ fee_net: null, supplier_invoice_no: null, supplier_invoice_date: null });
    expect("fee_tax_type" in (bodyOf(patch) as Record<string, unknown>)).toBe(false);
  });

  // 內建角色中有 manufacturing:write 的都有 purchasing:write；這是權限設定日後變動時的防護
  it("fg receipt hides the fee fields if a writer ever lacks purchasing:write", async () => {
    const view = roleView("warehouse", C1, "csrf-view", MFG_MODULES);
    const fetchMock = subcontractFg({}, { ...view, permissions: view.permissions.filter((p) => p !== "purchasing:write") });
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    expect(wrapper.find("[data-testid=fg-subcontract]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=fg-fee-no-permission]").text()).toContain("過帳後再請他們補填");
    await wrapper.get("[data-testid=hdr-labor_hours]").setValue("2");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/manufacturing/fg-receipts/f1", "PATCH");
    expect(Object.keys(bodyOf(patch) as Record<string, unknown>).filter((k) => k.startsWith("fee") || k.startsWith("supplier_invoice"))).toEqual([]);
  });

  it("new work order with the untouched blank material row lets the backend copy the bom", async () => {
    const fetchMock = stubApi(
      mfg({
        "POST /api/v1/inventory/items/match": { matches: { F001: { item_id: "i-f", archived: false } } },
        [`POST ${WO}`]: { result: "w1" },
        [`${WO}/w1`]: workOrder(),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/new");
    expect((wrapper.get("[data-testid=mat-base_qty-0]").element as HTMLInputElement).value).toBe("1");
    const picker = wrapper.get("[data-testid=picker-input]");
    await picker.setValue("F001");
    await picker.trigger("keydown", { key: "Enter" });
    await settle();
    await wrapper.get("[data-testid=hdr-planned_qty]").setValue("10");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=doc-error]").exists()).toBe(false);
    const [post] = callsTo(fetchMock, WO);
    expect(bodyOf(post)).toMatchObject({ item_id: "i-f", planned_qty: "10" });
    expect(bodyOf(post)).not.toHaveProperty("materials");
  });

  it("header qty from the backend shows without trailing zeros", async () => {
    stubApi(mfg({ [`${WO}/w1`]: workOrder({ planned_qty: "10.0000" }) }));
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect((wrapper.get("[data-testid=hdr-planned_qty]").element as HTMLInputElement).value).toBe("10");
  });

  it("issue over required asks for reason", async () => {
    stubApi(
      mfg({
        "/api/v1/manufacturing/issues/mi1": docOut("mfg_issue", "mi1", {
          doc_no: "MI-202611-0001",
          work_order_id: "w1",
          warehouse_id: "wh1",
          over_issue_reason: null,
          lines: [{ id: "l1", wo_material_id: "m1", item_id: "i-x", item_code: "X001", item_name: "鋼料", unit: "公斤", qty: "25", lot_no: null }],
          next_action: { verb: "post", label: "過帳領料單" },
        }),
        "POST /api/v1/manufacturing/issues/mi1/post": err(422, "issue_reason_required", "這張領料單會超領 鋼料 5 公斤，請填寫超領原因，例如報廢或試做"),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/issues/mi1");
    expect(wrapper.get("[data-testid=hdr-over_issue_reason]").attributes("aria-invalid")).toBeUndefined();
    expect((wrapper.get("[data-testid=mline-qty-0]").element as HTMLInputElement).value).toBe("25");
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=hdr-over_issue_reason]").attributes("aria-invalid")).toBe("true");
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe("這張領料單會超領 鋼料 5 公斤，請填寫超領原因，例如報廢或試做");
  });

  it("nav shows manufacturing only when module enabled", async () => {
    stubApi(
      mfg({
        [`${WO}?limit=50`]: { items: [{ id: "w1", doc_no: "WO-202611-0001", doc_date: "2026-11-05", status: "draft", status_label: "草稿" }], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders");
    const nav = wrapper.get("nav").text();
    expect(nav).toContain("製造");
    expect(nav).toContain("工單");
    expect(nav).toContain("BOM");
    expect(wrapper.get("[data-testid=doc-row]").text()).toContain("WO-202611-0001");
    const perms = ["manufacturing:read"];
    expect(erpNavGroups(ERP_NAV, { modules: ["inventory", "purchasing"], permissions: perms }).some((g) => g.group === "manufacturing")).toBe(false);
    expect(erpNavGroups(ERP_NAV, { modules: ["inventory", "purchasing", "manufacturing"], permissions: perms }).find((g) => g.group === "manufacturing")?.title).toBe("製造");
  });

  it("nav hides manufacturing for a company without the module", async () => {
    stubApi(base("owner", { "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null } }));
    const { wrapper } = await mountApp("/erp/items");
    expect(wrapper.get("nav").text()).not.toContain("製造");
  });
});
