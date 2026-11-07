import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h, ref } from "vue";
import ComponentLines from "../src/modules/manufacturing/production/ComponentLines.vue";
import { type ComponentColumn, type ComponentRow, blankComponent } from "../src/modules/manufacturing/production/componentLines";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, docOut, err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { C1, MFG_MODULES, roleView } from "./prodHarness";

/** SP2B 最後一輪修正：工單委外預設、用料貼上、補填加工費、提前完工原因、發料到協力廠、退料批號等。 */

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const WO = "/api/v1/manufacturing/work-orders";
const FG = "/api/v1/manufacturing/fg-receipts";
const MATCH = "/api/v1/inventory/items/match";

function mfg(over: Record<string, unknown> = {}) {
  return base("owner", { "/api/v1/workspace/view": roleView("owner", C1, "csrf-view", MFG_MODULES), ...over });
}

function sequence(...bodies: unknown[]) {
  let n = 0;
  return () => json(200, bodies[Math.min(n++, bodies.length - 1)]);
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
    planned_start: null,
    planned_end: null,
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

/** 在新工單選主件（輸入編號按 Enter，經完全相符比對帶入）。 */
async function pickItem(wrapper: Awaited<ReturnType<typeof mountApp>>["wrapper"], code: string): Promise<void> {
  const picker = wrapper.get("[data-testid=picker-input]");
  await picker.setValue(code);
  await picker.trigger("keydown", { key: "Enter" });
  await settle();
}

describe("SP2B fix wave: work order subcontract default (I1)", () => {
  it("picking a subcontract item ticks 委外加工 and lets the backend use the default supplier", async () => {
    const fetchMock = stubApi(
      mfg({
        [`POST ${MATCH}`]: { matches: { P01: { item_id: "i-p", archived: false } } },
        "/api/v1/inventory/items/i-p": { id: "i-p", code: "P01", name: "電鍍件", replenish: "subcontract", default_supplier_id: "s1" },
        [`POST ${WO}`]: { result: "w1" },
        [`${WO}/w1`]: workOrder({ subcontract: true, supplier_id: "s1", supplier_name: "精工電鍍" }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/new");
    expect((wrapper.get("[data-testid=hdr-subcontract]").element as HTMLInputElement).checked).toBe(false);
    await pickItem(wrapper, "P01");
    expect((wrapper.get("[data-testid=hdr-subcontract]").element as HTMLInputElement).checked).toBe(true);
    expect(wrapper.find("[data-testid=hdr-supplier_id]").exists()).toBe(true);
    await wrapper.get("[data-testid=hdr-planned_qty]").setValue("4");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=doc-error]").exists()).toBe(false);
    const body = bodyOf(callsTo(fetchMock, WO)[0]);
    expect(body).toMatchObject({ item_id: "i-p", planned_qty: "4", subcontract: true });
    expect(body).not.toHaveProperty("supplier_id");
  });

  it("picking an in-house item sends subcontract false so the saved order matches the box", async () => {
    const fetchMock = stubApi(
      mfg({
        [`POST ${MATCH}`]: { matches: { F001: { item_id: "i-f", archived: false } } },
        "/api/v1/inventory/items/i-f": { id: "i-f", code: "F001", name: "支架", replenish: "make", default_supplier_id: null },
        [`POST ${WO}`]: { result: "w1" },
        [`${WO}/w1`]: workOrder(),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/new");
    await pickItem(wrapper, "F001");
    expect((wrapper.get("[data-testid=hdr-subcontract]").element as HTMLInputElement).checked).toBe(false);
    expect(wrapper.find("[data-testid=hdr-supplier_id]").exists()).toBe(false);
    await wrapper.get("[data-testid=hdr-planned_qty]").setValue("10");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, WO)[0])).toMatchObject({ item_id: "i-f", subcontract: false });
  });

  it("supplier_required ticks the box and highlights the now visible supplier field", async () => {
    stubApi(
      mfg({
        [`POST ${MATCH}`]: { matches: { P01: { item_id: "i-p", archived: false } } },
        // 讀不到商品：不預填，交給後端依補貨方式決定
        "/api/v1/inventory/items/i-p": err(500, "internal", "暫時無法讀取"),
        [`POST ${WO}`]: err(422, "supplier_required", "委外加工的工單要選擇委外供應商"),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/new");
    await pickItem(wrapper, "P01");
    expect(wrapper.find("[data-testid=hdr-supplier_id]").exists()).toBe(false);
    await wrapper.get("[data-testid=hdr-planned_qty]").setValue("4");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe("委外加工的工單要選擇委外供應商");
    expect((wrapper.get("[data-testid=hdr-subcontract]").element as HTMLInputElement).checked).toBe(true);
    const supplier = wrapper.get("[data-testid=hdr-supplier_id]");
    expect(supplier.element.closest("label")?.classList.contains("erp-field--bad")).toBe(true);
  });
});

describe("SP2B fix wave: component editor (I2, M3)", () => {
  const COLUMNS: ComponentColumn[] = [
    { key: "line_qty", label: "用量", kind: "qty" },
    { key: "notes", label: "備註", kind: "text" },
  ];
  function host(rows: ComponentRow[]) {
    const model = ref<ComponentRow[]>(rows);
    const Host = defineComponent({
      setup: () => () =>
        h(ComponentLines, { modelValue: model.value, "onUpdate:modelValue": (v: ComponentRow[]) => (model.value = v), columns: COLUMNS, prefix: "c" }),
    });
    return { model, Host };
  }

  it("excel paste fills rows with one batch match and marks unknown codes", async () => {
    const fetchMock = stubApi({
      [`POST ${MATCH}`]: { matches: { X01: { item_id: "i-x", archived: false }, OLD: { item_id: "i-o", archived: true }, NOPE: null } },
    });
    const { model, Host } = host([blankComponent(COLUMNS)]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=c-item-0]").trigger("paste", { clipboardData: { getData: () => "X01\t2.5\t先噴砂\nOLD\t1\nNOPE\t3\t" } });
    await settle();
    const calls = callsTo(fetchMock, MATCH);
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ codes: ["X01", "OLD", "NOPE"], barcodes: ["X01", "OLD", "NOPE"] });
    expect(model.value).toHaveLength(3);
    expect(model.value[0]).toMatchObject({ item_id: "i-x", text: "X01", invalid: false, values: { line_qty: "2.5", notes: "先噴砂" } });
    expect(model.value[1]).toMatchObject({ item_id: null, invalid: true, hint: "這個商品已經封存" });
    expect(model.value[2]).toMatchObject({ item_id: null, invalid: true, hint: "找不到這個編號或條碼" });
    expect(wrapper.findAll("tbody tr")[2].classes()).toContain("erp-line--bad");
    wrapper.unmount();
  });

  it("a single-cell paste is left to the browser", async () => {
    const fetchMock = stubApi({});
    const { model, Host } = host([blankComponent(COLUMNS)]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=c-item-0]").trigger("paste", { clipboardData: { getData: () => "X01" } });
    await settle();
    expect(callsTo(fetchMock, MATCH)).toHaveLength(0);
    expect(model.value[0].text).toBe("");
    wrapper.unmount();
  });

  it("Enter moves to the next cell and appends a row at the last cell", async () => {
    stubApi({});
    const { model, Host } = host([blankComponent(COLUMNS)]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=c-item-0]").trigger("keydown", { key: "Enter" });
    expect(document.activeElement).toBe(wrapper.get("[data-testid=c-line_qty-0]").element);
    await wrapper.get("[data-testid=c-backflush-0]").trigger("keydown", { key: "Enter" });
    await settle();
    expect(model.value).toHaveLength(2);
    expect(document.activeElement).toBe(wrapper.get("[data-testid=c-item-1]").element);
    wrapper.unmount();
  });

  it("work order material notes copied from the BOM survive an edit", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: workOrder({ materials: [material({ notes: "先噴砂" })] }),
        [`PATCH ${WO}/w1`]: { result: "w1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect((wrapper.get("[data-testid=mat-notes-0]").element as HTMLInputElement).value).toBe("先噴砂");
    await wrapper.get("[data-testid=mat-line_qty-0]").setValue("3");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, `${WO}/w1`, "PATCH");
    expect(bodyOf(patch).materials).toEqual([{ item_id: "i-x", line_qty: "3", base_qty: "1", scrap_pct: "0", notes: "先噴砂", backflush: false }]);
  });

  it("work order material editor accepts an excel paste", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: workOrder(),
        [`POST ${MATCH}`]: { matches: { X01: { item_id: "i-x", archived: false }, Y01: { item_id: "i-y", archived: false } } },
        [`PATCH ${WO}/w1`]: { result: "w1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    await wrapper.get("[data-testid=mat-item-0]").trigger("paste", { clipboardData: { getData: () => "X01\t2\t1\t5\nY01\t4\t1\t0\t" } });
    await settle();
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, `${WO}/w1`, "PATCH");
    expect(bodyOf(patch).materials).toEqual([
      { item_id: "i-x", line_qty: "2", base_qty: "1", scrap_pct: "5", backflush: false },
      { item_id: "i-y", line_qty: "4", base_qty: "1", scrap_pct: "0", backflush: true },
    ]);
  });
});

describe("SP2B fix wave: work order actions (I3)", () => {
  it("complete_reason_required shows the reason form and resubmits with only the reason", async () => {
    const inProgress = workOrder({
      status: "in_progress",
      status_label: "生產中",
      row_version: 7,
      next_action: null,
      secondary_actions: [
        { verb: "complete", label: "完工" },
        { verb: "close", label: "結案" },
      ],
    });
    const done = workOrder({ status: "completed", status_label: "已完工", next_action: null, secondary_actions: [{ verb: "close", label: "結案" }] });
    let posts = 0;
    const fetchMock = stubApi(
      mfg({
        [`${WO}/w1`]: sequence(inProgress, inProgress, done),
        [`POST ${WO}/w1/complete`]: () => {
          posts += 1;
          return posts === 1 ? json(422, { error: { code: "complete_reason_required", message: "還沒做完 10 個就要完工，請寫下原因" } }) : json(200, { result: "w1" });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect(wrapper.find("[data-testid=wo-complete-reason]").exists()).toBe(false);
    await wrapper.get("[data-testid=verb-complete]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe("還沒做完 10 個就要完工，請寫下原因");
    const form = wrapper.get("[data-testid=wo-complete-reason]");
    await wrapper.get("[data-testid=wo-complete-reason-input]").setValue("客戶取消剩下的數量");
    await form.trigger("submit");
    await settle();
    const calls = callsTo(fetchMock, `${WO}/w1/complete`);
    expect(calls).toHaveLength(2);
    expect(bodyOf(calls[0])).toEqual({});
    expect(bodyOf(calls[1])).toEqual({ reason: "客戶取消剩下的數量" });
    expect(header(calls[1], "If-Match-Record")).toBe("7");
    expect(wrapper.find("[data-testid=wo-complete-reason]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=doc-status]").text()).toBe("已完工");
  });

  it("a subcontract work order shows the sent-to-subcontractor column", async () => {
    stubApi(
      mfg({
        [`${WO}/w1`]: workOrder({
          status: "released",
          status_label: "已下達",
          subcontract: true,
          supplier_id: "s1",
          supplier_name: "精工電鍍",
          next_action: null,
          materials: [material({ backflush: true, sent_qty: "2.0000", issued_qty: "0" })],
          create_actions: [{ kind: "mfg_issue", label: "發料到協力廠" }],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/work-orders/w1");
    expect(wrapper.get("[data-testid=wo-materials]").text()).toContain("已發料到協力廠");
    expect(wrapper.get("[data-testid=mat-sent-0]").text()).toBe("2");
    // 建立動作照後端給的清單顯示（後端不給委外工單「退料」時就沒有）
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("發料到協力廠");
    expect(wrapper.find("[data-testid=create-mfg_material_return]").exists()).toBe(false);
  });
});

describe("SP2B fix wave: fg receipt (I3, M5)", () => {
  const OPTIONS = { item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [{ value: "zero_rated", label: "零稅率（後端）" }, { value: "taxable", label: "應稅（後端）" }], replenish_kinds: [] };
  function posted(over: Record<string, unknown> = {}) {
    return docOut("mfg_fg_receipt", "f1", {
      doc_no: "FG-202611-0001",
      status: "posted",
      status_label: "已過帳",
      row_version: 6,
      work_order_id: "w2",
      qty: "4",
      fee_net: null,
      fee_tax_type: null,
      secondary_actions: [{ verb: "set_subcontract_fee", label: "填寫委外加工費（後端）" }],
      ...over,
    });
  }
  const subcontractWo = workOrder({ id: "w2", status: "completed", subcontract: true, supplier_id: "s1", supplier_name: "精工電鍍", subcontract_unit_price_minor: 12500 });

  it("fill-later form posts only the fee keys with the current row version", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${FG}/f1`]: sequence(posted(), posted({ fee_net: 500, fee_tax_type: "taxable", fee_tax: 25, fee_total: 525, secondary_actions: [] })),
        [`${WO}/w2`]: subcontractWo,
        "/api/v1/erp/options": OPTIONS,
        [`POST ${FG}/f1/set_subcontract_fee`]: { result: "f1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    await settle();
    const form = wrapper.get("[data-testid=fg-fee-later]");
    // 按鈕文字取自後端；這個動作不放進一般的次要按鈕
    expect(wrapper.get("[data-testid=fg-fee-later-save]").text()).toBe("填寫委外加工費（後端）");
    expect(wrapper.find("[data-testid=verb-set_subcontract_fee]").exists()).toBe(false);
    // 沒有已存的稅別時，預設是後端選項的第一個
    expect((wrapper.get("[data-testid=fg-fee-later-tax-type]").element as HTMLSelectElement).value).toBe("zero_rated");
    await form.trigger("submit");
    await settle();
    expect(callsTo(fetchMock, `${FG}/f1/set_subcontract_fee`)).toHaveLength(0);
    await wrapper.get("[data-testid=fg-fee-later-net]").setValue("500");
    await wrapper.get("[data-testid=fg-fee-later-tax-type]").setValue("taxable");
    await form.trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, `${FG}/f1/set_subcontract_fee`);
    expect(bodyOf(post)).toEqual({ fee_net: 500, fee_tax_type: "taxable" });
    expect(header(post, "If-Match-Record")).toBe("6");
    expect(wrapper.find("[data-testid=fg-fee-later]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=fg-fee-total]").text()).toContain("合計 525 元");
  });

  it("fill-later form includes the invoice when filled", async () => {
    const fetchMock = stubApi(
      mfg({
        [`${FG}/f1`]: posted(),
        [`${WO}/w2`]: subcontractWo,
        "/api/v1/erp/options": OPTIONS,
        [`POST ${FG}/f1/set_subcontract_fee`]: { result: "f1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    await settle();
    await wrapper.get("[data-testid=fg-fee-later-net]").setValue("500");
    await wrapper.get("[data-testid=fg-fee-later-invoice-no]").setValue("AB12345678");
    await wrapper.get("[data-testid=fg-fee-later-invoice-date]").setValue("2026-11-20");
    await wrapper.get("[data-testid=fg-fee-later]").trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, `${FG}/f1/set_subcontract_fee`);
    expect(bodyOf(post)).toEqual({ fee_net: 500, fee_tax_type: "zero_rated", supplier_invoice_no: "AB12345678", supplier_invoice_date: "2026-11-20" });
  });

  it("no fill-later form without the backend verb", async () => {
    stubApi(mfg({ [`${FG}/f1`]: posted({ secondary_actions: [] }), [`${WO}/w2`]: subcontractWo, "/api/v1/erp/options": OPTIONS }));
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    await settle();
    expect(wrapper.find("[data-testid=fg-fee-later]").exists()).toBe(false);
  });

  it("a failed work order read is shown instead of silently hiding the fee section", async () => {
    stubApi(mfg({ [`${FG}/f1`]: posted(), [`${WO}/w2`]: err(500, "internal", "伺服器暫時無法回應"), "/api/v1/erp/options": OPTIONS }));
    const { wrapper } = await mountApp("/erp/manufacturing/fg-receipts/f1");
    await settle();
    expect(wrapper.get("[data-testid=fg-wo-error]").text()).toContain("伺服器暫時無法回應");
    expect(wrapper.find("[data-testid=fg-fee-later]").exists()).toBe(false);
  });
});

describe("SP2B fix wave: issue and return pages (M4, M9, I3)", () => {
  const ISSUES = "/api/v1/manufacturing/issues";
  const RETURNS = "/api/v1/manufacturing/returns";

  it("a subcontract send takes its title from the backend and has no over-issue reason", async () => {
    stubApi(
      mfg({
        [`${ISSUES}/mi1`]: docOut("mfg_issue", "mi1", {
          doc_no: "MI-202611-0002",
          subcontract: true,
          work_order_id: "w2",
          warehouse_id: "wh1",
          over_issue_reason: null,
          flow: [
            { kind: "mfg_work_order", id: "w2", doc_no: "WO-202611-0002", label: "工單", state: "done", progress: null },
            { kind: "mfg_issue", id: "mi1", doc_no: "MI-202611-0002", label: "發料到協力廠", state: "pending", progress: null },
          ],
          lines: [{ id: "l1", wo_material_id: "m1", item_id: "i-x", item_code: "X001", item_name: "鋼料", unit: "公斤", qty: "2", lot_no: null }],
          next_action: { verb: "post", label: "確認發料到協力廠" },
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/issues/mi1");
    expect(wrapper.get("h1").text()).toBe("發料到協力廠");
    expect(wrapper.find("[data-testid=hdr-over_issue_reason]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=doc-primary]").text()).toBe("確認發料到協力廠");
  });

  function returnDoc(over: Record<string, unknown> = {}) {
    return docOut("mfg_material_return", "mr1", {
      doc_no: "MR-202611-0001",
      work_order_id: "w1",
      warehouse_id: "wh1",
      lines: [{ id: "r1", wo_material_id: "m1", item_id: "i-x", item_code: "X001", item_name: "鋼料", unit: "公斤", qty: "3", lot_id: null, lot_no: null }],
      next_action: { verb: "post", label: "確認退料" },
      ...over,
    });
  }
  const lotItems = { "/api/v1/inventory/items?lot_tracked=true&limit=1": { items: [{ id: "i-x" }], next_cursor: null } };
  /** 工單用料帶後端的可退批號（`returnable_lots`）。 */
  const woWithLots = {
    [`${WO}/w1`]: workOrder({
      status: "in_progress",
      materials: [material({ issued_qty: "5", returnable_lots: [{ lot_no: "L1", qty: "2.0000" }, { lot_no: "L2", qty: "1.5000" }] })],
    }),
  };

  it("return page sends no lines when untouched and the edited lines when changed", async () => {
    const fetchMock = stubApi(mfg({ ...lotItems, ...woWithLots, [`${RETURNS}/mr1`]: returnDoc(), [`PATCH ${RETURNS}/mr1`]: { result: "mr1" } }));
    const { wrapper } = await mountApp("/erp/manufacturing/returns/mr1");
    await settle();
    expect(wrapper.get("[data-testid=return-lot-hint]").text()).toContain("這張工單領出、還沒退回的批號");
    // 批號從後端給的可退批號選，並顯示各自的可退量
    const lot = wrapper.get("[data-testid=mline-lot-0]");
    expect(lot.element.tagName).toBe("SELECT");
    expect(lot.findAll("option").map((o) => o.text())).toEqual(["（請選擇批號）", "L1（可退 2 公斤）", "L2（可退 1.5 公斤）"]);
    await wrapper.get("[data-testid=hdr-notes]").setValue("剩料");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [first] = callsTo(fetchMock, `${RETURNS}/mr1`, "PATCH");
    expect(bodyOf(first)).not.toHaveProperty("lines");

    await wrapper.get("[data-testid=mline-qty-0]").setValue("2");
    await wrapper.get("[data-testid=mline-lot-0]").setValue("L1");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [, second] = callsTo(fetchMock, `${RETURNS}/mr1`, "PATCH");
    expect(bodyOf(second).lines).toEqual([{ wo_material_id: "m1", qty: "2", lot_no: "L1" }]);
  });

  it("a material issued from two lots splits into two return lines", async () => {
    const fetchMock = stubApi(mfg({ ...lotItems, ...woWithLots, [`${RETURNS}/mr1`]: returnDoc(), [`PATCH ${RETURNS}/mr1`]: { result: "mr1" } }));
    const { wrapper } = await mountApp("/erp/manufacturing/returns/mr1");
    await settle();
    await wrapper.get("[data-testid=mline-qty-0]").setValue("2");
    await wrapper.get("[data-testid=mline-lot-0]").setValue("L1");
    await wrapper.get("[data-testid=mline-split-0]").trigger("click");
    expect((wrapper.get("[data-testid=mline-qty-1]").element as HTMLInputElement).value).toBe("");
    await wrapper.get("[data-testid=mline-qty-1]").setValue("1");
    await wrapper.get("[data-testid=mline-lot-1]").setValue("L2");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, `${RETURNS}/mr1`, "PATCH");
    expect(bodyOf(patch).lines).toEqual([
      { wo_material_id: "m1", qty: "2", lot_no: "L1" },
      { wo_material_id: "m1", qty: "1", lot_no: "L2" },
    ]);
  });

  it("without the work order's lots the lot is typed and lot_missing shows verbatim", async () => {
    stubApi(
      mfg({
        ...lotItems,
        [`${RETURNS}/mr1`]: returnDoc(),
        [`PATCH ${RETURNS}/mr1`]: err(404, "lot_missing", "找不到這個批號（後端）"),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/returns/mr1");
    await settle();
    // 讀不到工單（這裡沒有模擬）時說明，並改成直接輸入批號
    expect(wrapper.get("[data-testid=return-lots-error]").text()).toContain("讀不到工單的可退批號");
    expect(wrapper.get("[data-testid=mline-lot-0]").element.tagName).toBe("INPUT");
    await wrapper.get("[data-testid=mline-lot-0]").setValue("ZZ");
    await wrapper.get("[data-testid=doc-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe("找不到這個批號（後端）");
  });
});

describe("SP2B fix wave: subcontract returns", () => {
  it("a return on a subcontract work order shows the backend rejection verbatim", async () => {
    stubApi(
      mfg({
        "/api/v1/manufacturing/returns/mr2": docOut("mfg_material_return", "mr2", {
          doc_no: "MR-202611-0002",
          work_order_id: "w2",
          warehouse_id: "wh1",
          lines: [{ id: "r1", wo_material_id: "m1", item_id: "i-x", item_code: "X001", item_name: "鋼料", unit: "公斤", qty: "1", lot_id: null, lot_no: null }],
          next_action: { verb: "post", label: "確認退料" },
        }),
        [`${WO}/w2`]: workOrder({ id: "w2", status: "in_progress", subcontract: true, materials: [material({ returnable_lots: [] })] }),
        "POST /api/v1/manufacturing/returns/mr2/post": err(422, "payload_invalid", "協力廠的剩料請用調撥單從「精工電鍍（委外）」倉調回"),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/returns/mr2");
    await settle();
    await wrapper.get("[data-testid=doc-primary]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=doc-error]").text()).toBe("協力廠的剩料請用調撥單從「精工電鍍（委外）」倉調回");
  });
});

describe("SP2B fix wave: links and option failures (M2, T9-M4)", () => {
  it("items page searches the code passed in the link", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?q=X01&limit=50": { items: [{ id: "i-x", code: "X01", name: "鋼料", stock_unit: "公斤", sale_price_minor: 0, row_version: 1, archived_at: null }], next_cursor: null },
      }),
    );
    const { wrapper } = await mountApp("/erp/items?q=X01");
    await settle();
    expect((wrapper.get("[data-testid=item-search]").element as HTMLInputElement).value).toBe("X01");
    expect(fetchMock.mock.calls.some((c) => c[0] === "/api/v1/inventory/items?q=X01&limit=50")).toBe(true);
    expect(wrapper.get("[data-testid=item-row]").text()).toContain("X01 鋼料");
  });

  it("item form keeps stock fields hidden and unsent when the options cannot be read", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        "/api/v1/erp/options": err(500, "internal", "暫時無法讀取"),
        "POST /api/v1/inventory/items": { result: "i9" },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await settle();
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=item-options-failed]").text()).toContain("讀不到商品種類的設定");
    expect(wrapper.find("[data-testid=item-field-safety_stock]").exists()).toBe(false);
    await wrapper.get("[data-testid=item-field-name]").setValue("顧問服務");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    const sent = bodyOf(callsTo(fetchMock, "/api/v1/inventory/items")[0]);
    for (const k of ["lot_tracked", "safety_stock", "reorder_point", "replenish", "shelf_life_days"]) expect(sent).not.toHaveProperty(k);
  });
});
