import { mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { defineComponent, h, ref } from "vue";
import { createMemoryHistory, createRouter } from "vue-router";
import { setCompanyId, setMode, setSession } from "../src/api/client";
import type { DocOut, EditableLine } from "../src/api/types";
import DocPage from "../src/modules/shared/production/DocPage.vue";
import ItemPicker from "../src/modules/shared/production/ItemPicker.vue";
import LineEditor from "../src/modules/shared/production/LineEditor.vue";
import VoidPanel from "../src/modules/shared/production/VoidPanel.vue";
import { docVerb } from "../src/modules/shared/production/docApi";
import { blankLine } from "../src/modules/shared/production/lines";
import { useErpFlags } from "../src/modules/shared/production/useErpFlags";
import { bodyOf, callsTo, header, resetClient, settle, stubApi } from "./authHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const COLUMNS = [
  { key: "qty", label: "數量", kind: "qty" },
  { key: "unit_price", label: "單價", kind: "money" },
] as const;

function editorHost(lines: EditableLine[]) {
  const model = ref<EditableLine[]>(lines);
  const Host = defineComponent({
    setup: () => () =>
      h(LineEditor, {
        modelValue: model.value,
        "onUpdate:modelValue": (v: EditableLine[]) => (model.value = v),
        columns: [...COLUMNS],
        showWarehouse: false,
        showLot: false,
      }),
  });
  return { model, Host };
}

describe("erp shared components", () => {
  it("line editor keyboard entry and excel paste", async () => {
    const fetchMock = stubApi({
      "POST /api/v1/inventory/items/match": () =>
        new Response(
          JSON.stringify({ matches: { P000001: { item_id: "i1", item_type: "stock", tax_type: "taxable", archived: false }, NOPE: null } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    });
    const { model, Host } = editorHost([blankLine()]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=line-item-0]").trigger("paste", {
      clipboardData: { getData: () => "P000001\t3\t50\nNOPE\t1\t10" },
    });
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/inventory/items/match");
    expect(bodyOf(call)).toEqual({ codes: ["P000001", "NOPE"], barcodes: ["P000001", "NOPE"] });
    expect(model.value).toHaveLength(2);
    expect(model.value[0]).toMatchObject({ item_id: "i1", qty: "3", unit_price: "50", invalid: false });
    expect(typeof model.value[0].qty).toBe("string");
    expect(model.value[1]).toMatchObject({ item_id: null, text: "NOPE", invalid: true });
    expect(wrapper.findAll("tbody tr")[1].classes()).toContain("erp-line--bad");
    expect((wrapper.get("[data-testid=line-item-1]").element as HTMLInputElement).value).toBe("NOPE");
    // 最後一格按 Enter 新增一列
    await wrapper.get("[data-testid=line-unit_price-1]").trigger("keydown", { key: "Enter" });
    await settle();
    expect(model.value).toHaveLength(3);
    // 中間的格子按 Enter 移到下一格
    await wrapper.get("[data-testid=line-qty-0]").trigger("keydown", { key: "Enter" });
    expect(document.activeElement).toBe(wrapper.get("[data-testid=line-unit_price-0]").element);
    wrapper.unmount();
  });

  it("primary action follows next_action", async () => {
    setMode("production");
    setCompanyId("c1");
    setSession({ csrf: "t", version: 1 });
    const fetchMock = stubApi({
      "POST /api/v1/purchasing/purchase-orders/d1/post": () =>
        new Response(JSON.stringify({ result: "d1" }), { status: 200, headers: { "Content-Type": "application/json" } }),
    });
    const doc = {
      id: "d1", kind: "purchase_order", doc_no: "PO0001", doc_date: "2026-11-04", status: "draft", row_version: 3, notes: null,
      lines: [], flow: [], void: { allowed: true, reason: null, alternative: null },
      next_action: { verb: "post", label: "確認進貨" },
    } as DocOut;
    const Host = defineComponent({
      setup: () => () =>
        h(DocPage, {
          doc, title: "進貨單",
          onAction: (verb: string) => void docVerb("/api/v1/purchasing/purchase-orders", doc.id, verb, doc.row_version),
        }),
    });
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: "/:p(.*)*", component: { render: () => null } }] });
    const wrapper = mount(Host, { global: { plugins: [router] } });
    const primary = wrapper.findAll(".btn--primary");
    expect(primary).toHaveLength(1);
    expect(primary[0].text()).toBe("確認進貨");
    await primary[0].trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/purchasing/purchase-orders/d1/post");
    expect(header(call, "If-Match-Record")).toBe("3");
  });

  it("void panel explains and offers alternative", async () => {
    const reason = "這張出貨單已經開了發票 AB12345678，不能作廢。要退貨請開銷貨退回單。";
    const wrapper = mount(VoidPanel, {
      props: { void: { allowed: false, reason, alternative: { kind: "sales_return", verb: "return", label: "改開銷貨退回單" } } },
    });
    expect(wrapper.text()).toContain(reason);
    const btn = wrapper.get("button");
    expect(btn.text()).toBe("改開銷貨退回單");
    await btn.trigger("click");
    expect(wrapper.emitted("alternative")?.[0]).toEqual(["sales_return"]);
  });

  it("single warehouse hides warehouse column", async () => {
    const wh = (id: string) => ({ id, code: id, name: id, kind: "warehouse", nettable: true, row_version: 1, archived_at: null });
    for (const [rows, shown] of [[[wh("w1")], false], [[wh("w1"), wh("w2")], true]] as const) {
      stubApi({
        "/api/v1/inventory/warehouses": { items: rows, next_cursor: null },
        "/api/v1/inventory/items?lot_tracked=true&limit=1": { items: [], next_cursor: null },
      });
      const Host = defineComponent({
        setup() {
          const flags = useErpFlags();
          const lines = ref<EditableLine[]>([blankLine()]);
          return () =>
            h(LineEditor, {
              modelValue: lines.value, "onUpdate:modelValue": (v: EditableLine[]) => (lines.value = v),
              columns: [...COLUMNS], showWarehouse: flags.multiWarehouse.value, showLot: flags.hasLotItems.value,
            });
        },
      });
      const wrapper = mount(Host);
      await settle();
      expect(wrapper.text().includes("倉庫")).toBe(shown);
      expect(wrapper.text().includes("批號")).toBe(false);
    }
  });

  it("numeric codes and hyphenated barcodes go to both lists unchanged", async () => {
    const fetchMock = stubApi({
      "POST /api/v1/inventory/items/match": () =>
        new Response(
          JSON.stringify({ matches: { "1001": { item_id: "i1", item_type: "goods", tax_type: "taxable", archived: false }, "4710-088-0001": { item_id: "i2", item_type: "goods", tax_type: "taxable", archived: false } } }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    });
    const { model, Host } = editorHost([blankLine()]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=line-item-0]").trigger("paste", { clipboardData: { getData: () => "1001\t2\t5\n4710-088-0001\t1\t9" } });
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/inventory/items/match");
    expect(bodyOf(call)).toEqual({ codes: ["1001", "4710-088-0001"], barcodes: ["1001", "4710-088-0001"] });
    expect(model.value[0]).toMatchObject({ item_id: "i1", invalid: false });
    expect(model.value[1]).toMatchObject({ item_id: "i2", invalid: false });
    wrapper.unmount();
  });

  it("match 422 shows a plain message", async () => {
    stubApi({
      "POST /api/v1/inventory/items/match": () =>
        new Response(JSON.stringify({ error: { code: "too_many_inputs", message: "一次最多比對 1000 筆" } }), { status: 422, headers: { "Content-Type": "application/json" } }),
    });
    const { Host } = editorHost([blankLine()]);
    const wrapper = mount(Host, { attachTo: document.body });
    await wrapper.get("[data-testid=line-item-0]").trigger("paste", { clipboardData: { getData: () => "A\t1\t1\nB\t1\t1" } });
    await settle();
    expect(wrapper.text()).toContain("一次貼上的商品太多");
    await wrapper.get("[data-testid=line-item-0]").trigger("paste", { clipboardData: { getData: () => `${"X".repeat(101)}\t1\t1\nB\t1\t1` } });
    await settle();
    expect(wrapper.text()).toContain("最多 100 個字");
    wrapper.unmount();
  });

  it("picker falls back to the search list and never auto-selects", async () => {
    stubApi({
      "POST /api/v1/inventory/items/match": { matches: { 筆: null } },
      "/api/v1/inventory/items?q=%E7%AD%86&limit=10": { items: [{ id: "i1", code: "P1", name: "原子筆", archived_at: null }, { id: "i2", code: "P2", name: "鉛筆", archived_at: null }], next_cursor: null },
    });
    const wrapper = mount(ItemPicker, { props: { modelValue: null } });
    const input = wrapper.get("[data-testid=picker-input]");
    await input.setValue("筆");
    await input.trigger("keydown", { key: "Enter" });
    await settle();
    expect(wrapper.findAll("[data-testid=picker-results] button")).toHaveLength(2);
    expect(wrapper.emitted("update:modelValue")?.some((e) => e[0] === "i1")).toBeFalsy();
    await wrapper.findAll("[data-testid=picker-results] button")[1].trigger("click");
    expect(wrapper.emitted("update:modelValue")?.at(-1)).toEqual(["i2"]);
  });
});
