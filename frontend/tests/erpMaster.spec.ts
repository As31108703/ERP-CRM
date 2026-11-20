import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, customer, roleView } from "./prodHarness";
import { ERP_NAV, erpNavGroups } from "../src/modules/shared/production/routes";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const MODS = ["crm", "inventory", "purchasing", "sales"];

function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", MODS),
    ...over,
  };
}

const err = (status: number, code: string, message: string) => () => json(status, { error: { code, message } });

describe("erp master data pages", () => {
  it("create bundle item", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        "POST /api/v1/inventory/items/match": { matches: { "4710001": { item_id: "i9", item_type: "goods", tax_type: "taxable", archived: false } } },
        "POST /api/v1/inventory/items": err(422, "bundle_mixed_tax", "組合商品的組成必須是同一種稅別，請拆成兩個組合。"),
        "/api/v1/erp/options": {
          item_types: [{ value: "goods", label: "一般商品", stocked: true }, { value: "bundle", label: "組合商品", stocked: false }],
          channel_kinds: [],
          tax_types: [{ value: "taxable", label: "應稅（後端）" }, { value: "exempt", label: "免稅（後端）" }],
          replenish_kinds: [{ value: "buy", label: "外購（後端）" }, { value: "make", label: "自製（後端）" }],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/items");
    await wrapper.get("[data-testid=item-create]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=bundle-lines]").exists()).toBe(false);
    // 稅別的選項與名稱來自後端 `/erp/options` 的 `tax_types`
    expect(wrapper.findAll("[data-testid=item-field-tax_type] option").map((o) => o.text())).toEqual(["應稅（後端）", "免稅（後端）"]);
    // 補貨方式的選項與名稱來自後端 `/erp/options` 的 `replenish_kinds`，前端不另存一份
    expect(wrapper.findAll("[data-testid=item-field-replenish] option").map((o) => o.text())).toEqual(["（依商品種類預設）", "外購（後端）", "自製（後端）"]);
    await wrapper.get("[data-testid=item-field-name]").setValue("禮盒");
    await wrapper.get("[data-testid=item-field-item_type]").setValue("bundle");
    expect(wrapper.find("[data-testid=bundle-lines]").exists()).toBe(true);
    const pick = wrapper.get("[data-testid=bundle-lines] [data-testid=picker-input]");
    await pick.setValue("4710001");
    await pick.trigger("keydown", { key: "Enter" });
    await settle();
    await wrapper.get("[data-testid=bundle-qty-0]").setValue("2");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    const [post] = callsTo(fetchMock, "/api/v1/inventory/items");
    expect(bodyOf(post)).toMatchObject({ item_type: "bundle", bundle_lines: [{ component_item_id: "i9", qty: "2" }] });
    expect(wrapper.get("[data-testid=item-error]").text()).toContain("組成必須是同一種稅別");
  });

  it("supplier form validates tax id and bank account", async () => {
    let code = "tax_id_invalid";
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/purchasing/suppliers?limit=50": { items: [], next_cursor: null },
        "POST /api/v1/purchasing/suppliers": () => json(422, { error: { code, message: "後端訊息" } }),
      }),
    );
    const { wrapper } = await mountApp("/erp/suppliers");
    await wrapper.get("[data-testid=supplier-create]").trigger("click");
    await wrapper.get("[data-testid=supplier-field-name]").setValue("大大貿易");
    await wrapper.get("[data-testid=supplier-field-tax_id]").setValue("12345678");
    await wrapper.get("[data-testid=supplier-add-bank]").trigger("click");
    await wrapper.get("[data-testid=supplier-bank_code-0]").setValue("822");
    await wrapper.get("[data-testid=supplier-account_no-0]").setValue("123456789012");
    await wrapper.get("[data-testid=supplier-form]").trigger("submit");
    await settle();
    const [first] = callsTo(fetchMock, "/api/v1/purchasing/suppliers");
    expect(bodyOf(first)).toMatchObject({ name: "大大貿易", profile: { tax_id: "12345678", payment_terms: "cash", terms_days: 0, bank_accounts: [{ bank_code: "822", account_no: "123456789012" }] } });
    // 統一編號的錯誤照登後端訊息原文，前端不改寫
    expect(wrapper.get("[data-testid=supplier-error]").text()).toBe("後端訊息");
    code = "bank_account_taken";
    await wrapper.get("[data-testid=supplier-form]").trigger("submit");
    await settle();
    // 銀行帳號的錯誤照登後端訊息原文，前端不改寫
    expect(wrapper.get("[data-testid=supplier-error]").text()).toBe("後端訊息");
  });

  it("warehouse kinds and payment terms come from erp options", async () => {
    // 名稱照後端 `/erp/options`（SP6 T3 m3）；前端不另存「倉庫／委外廠」「現結」名稱表
    stubApi(
      base("owner", {
        "/api/v1/erp/options": {
          warehouse_kinds: [{ value: "warehouse", label: "一般倉庫（後端）" }, { value: "store", label: "門市（後端）" }, { value: "subcontractor", label: "委外加工廠（後端）" }],
          payment_terms: [{ value: "cash", label: "現結（後端）" }, { value: "monthly", label: "月結（後端）" }],
        },
        "/api/v1/inventory/warehouses": { items: [{ id: "w2", code: "SUB1", name: "代工廠", kind: "subcontractor", nettable: false, row_version: 1, archived_at: null }] },
        "/api/v1/purchasing/suppliers?limit=50": { items: [], next_cursor: null },
        "POST /api/v1/inventory/warehouses": { result: "w9" },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/warehouses");
    expect(wrapper.get("[data-testid=warehouse-row]").text()).toContain("委外加工廠（後端）");
    await wrapper.get("[data-testid=warehouse-create]").trigger("click");
    const kinds = wrapper.get("[data-testid=warehouse-field-kind]").findAll("option");
    expect(kinds.map((o) => o.text())).toEqual(["一般倉庫（後端）", "門市（後端）", "委外加工廠（後端）"]);
    await router.push("/erp/suppliers");
    await settle();
    await wrapper.get("[data-testid=supplier-create]").trigger("click");
    const terms = wrapper.get("[data-testid=supplier-field-payment_terms]").findAll("option");
    expect(terms.map((o) => [o.attributes("value"), o.text()])).toEqual([["cash", "現結（後端）"], ["monthly", "月結（後端）"]]);
  });

  it("customer profile section and duplicate hint", async () => {
    const fetchMock = stubApi(
      base("owner", {
        "/api/v1/crm/records?collection=customers&limit=50": { items: [customer("c1")], next_cursor: null },
        "/api/v1/crm/customers/duplicates?email=a%40b.com": { ids: ["c7"] },
        "POST /api/v1/crm/customers": { result: "c8" },
        "/api/v1/crm/customers/c1/profile": () => json(404, { error: { code: "profile_missing", message: "沒有交易資料" } }),
        "PATCH /api/v1/crm/customers/c1/profile": { result: "c1" },
      }),
    );
    const { wrapper } = await mountApp("/m/crm");
    await wrapper.get("[data-testid=crm-create]").trigger("click");
    await wrapper.get("[data-testid=crm-field-name]").setValue("新客戶");
    await wrapper.get("[data-testid=crm-field-email]").setValue("a@b.com");
    await wrapper.get("[data-testid=crm-field-email]").trigger("change");
    await settle();
    expect(wrapper.get("[data-testid=crm-duplicate-hint]").text()).toContain("可能已經有");
    await wrapper.get("[data-testid=crm-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/crm/customers")).toHaveLength(1);
    // 交易資料：舊客戶沒有資料時顯示空白表單，第一次儲存才建立
    await wrapper.get("[data-testid=crm-profile-c1]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=profile-field-tax_id]").setValue("04595257");
    await wrapper.get("[data-testid=profile-form]").trigger("submit");
    await settle();
    const [patch] = callsTo(fetchMock, "/api/v1/crm/customers/c1/profile", "PATCH");
    expect(bodyOf(patch)).toMatchObject({ tax_id: "04595257" });
    expect(header(patch, "If-Match-Record")).toBe("1");
  });

  it("opening date setting locked", async () => {
    stubApi(
      base("owner", {
        "/api/v1/company": { company: { id: C1, name: "好客商行", tax_id: "04595257", industry: "retail", modules: MODS, created_at: "2026-11-01T00:00:00Z" } },
        "/api/templates": { items: [], defaults: {} },
        "/api/v1/erp/settings": { opening_date: "2026-11-01", row_version: 2, opening_date_locked: true },
      }),
    );
    const { wrapper } = await mountApp("/company");
    const input = wrapper.get("[data-testid=opening-date]");
    expect((input.element as HTMLInputElement).disabled).toBe(true);
    expect(wrapper.get("[data-testid=opening-date-locked]").text()).toContain("已經有過帳的單據");
  });

  it("nav shows modules by permission", async () => {
    stubApi(
      base("sales", {
        "/api/v1/inventory/items?limit=50": { items: [], next_cursor: null },
        "/api/v1/inventory/warehouses": { items: [], next_cursor: null },
      }),
    );
    const { wrapper, router } = await mountApp("/erp/items");
    const nav = wrapper.get("nav").text();
    expect(nav).toContain("商品");
    expect(nav).not.toContain("零售");
    expect(wrapper.find("[data-testid=item-create]").exists()).toBe(false);
    await router.push("/erp/warehouses");
    await settle();
    expect(wrapper.find("[data-testid=page-warehouses]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=warehouse-create]").exists()).toBe(false);
    // 零售群組只在公司啟用零售且有權限時出現
    const retail = [{ key: "r", label: "零售測試", to: "/erp/r", permission: "retail:read", module: "retail", group: "retail" as const }];
    const view = (modules: string[]) => ({ modules, permissions: ["retail:read"] });
    expect(erpNavGroups(retail, view(["inventory"])).length).toBe(0);
    expect(erpNavGroups(retail, view(["retail"]))[0].title).toBe("零售");
    expect(ERP_NAV.every((n) => n.to.startsWith("/erp/"))).toBe(true);
  });
});
