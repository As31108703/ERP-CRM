import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, err } from "./erpDocHarness";
import { C1, MFG_MODULES, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const BOM = "/api/v1/manufacturing/boms";

/** 啟用製造模組的公司。 */
function mfg(role: Parameters<typeof roleView>[0], over: Record<string, unknown> = {}, perms?: string[]) {
  const view = roleView(role, C1, "csrf-view", MFG_MODULES);
  return base(role, { "/api/v1/workspace/view": perms ? { ...view, permissions: perms } : view, ...over });
}

function bom(over: Record<string, unknown> = {}) {
  return {
    id: "b1",
    item_id: "i-f",
    item_code: "F001",
    item_name: "支架",
    item_unit: "個",
    version: 1,
    base_qty: "1",
    status: "draft",
    status_label: "草稿",
    notes: null,
    row_version: 2,
    lines: [],
    next_action: { verb: "activate", label: "啟用" },
    secondary_actions: [],
    ...over,
  };
}

const X_LINE = { id: "bl1", line_no: 1, component_item_id: "i-x", code: "X001", name: "鋼料", unit: "公斤", qty: "2.0000", scrap_pct: "5.00", backflush: true, notes: null };

/** 依呼叫次數回應不同的內容（寫入後重新讀取會拿到新版本）。 */
function sequence(...bodies: unknown[]) {
  let n = 0;
  return () => new Response(JSON.stringify(bodies[Math.min(n++, bodies.length - 1)]), { status: 200, headers: { "Content-Type": "application/json" } });
}

const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));

describe("erp manufacturing bom pages", () => {
  it("edit draft then activate", async () => {
    const fetchMock = stubApi(
      mfg("owner", {
        [`${BOM}/b1`]: sequence(bom(), bom({ row_version: 3, lines: [X_LINE] })),
        "POST /api/v1/inventory/items/match": {
          matches: {
            X001: { item_id: "i-x", item_type: "material", tax_type: "taxable", archived: false },
            S001: { item_id: "i-s", item_type: "semi", tax_type: "taxable", archived: false },
          },
        },
        [`PATCH ${BOM}/b1`]: { result: "b1" },
        [`POST ${BOM}/b1/activate`]: { result: "b1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/boms/b1");
    expect(wrapper.get("[data-testid=bom-status]").text()).toBe("草稿");
    await wrapper.get("[data-testid=bom-line-item-0]").setValue("X001");
    await wrapper.get("[data-testid=bom-line-qty-0]").setValue("2");
    await wrapper.get("[data-testid=bom-line-add]").trigger("click");
    await wrapper.get("[data-testid=bom-line-item-1]").setValue("S001");
    await wrapper.get("[data-testid=bom-line-qty-1]").setValue("1.5");
    await wrapper.get("[data-testid=bom-line-backflush-1]").setValue(false);
    await wrapper.get("[data-testid=bom-save]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchMock, `${BOM}/b1`, "PATCH");
    expect(header(patch, "If-Match-Record")).toBe("2");
    const lines = bodyOf(patch).lines as Record<string, unknown>[];
    expect(lines).toEqual([
      { component_item_id: "i-x", qty: "2", backflush: true },
      { component_item_id: "i-s", qty: "1.5", backflush: false },
    ]);
    expect(lines.every((l) => typeof l.qty === "string")).toBe(true);
    // 重新讀取後以新的 row_version 啟用
    await wrapper.get("[data-testid=bom-primary]").trigger("click");
    await settle();
    const [activate] = callsTo(fetchMock, `${BOM}/b1/activate`);
    expect(header(activate, "If-Match-Record")).toBe("3");
  });

  it("active bom is read only with copy button", async () => {
    const fetchMock = stubApi(
      mfg("owner", {
        [`${BOM}/b1`]: bom({
          status: "active",
          status_label: "使用中",
          lines: [X_LINE],
          next_action: null,
          secondary_actions: [
            { verb: "copy", label: "複製成新版本" },
            { verb: "deactivate", label: "停用" },
          ],
        }),
        [`POST ${BOM}/b1/copy`]: { result: "b2" },
        [`${BOM}/b2`]: bom({ id: "b2", version: 2, lines: [X_LINE] }),
      }),
    );
    const { wrapper, router } = await mountApp("/erp/manufacturing/boms/b1");
    expect(wrapper.find("[data-testid=bom-line-item-0]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=bom-save]").exists()).toBe(false);
    const view = wrapper.get("[data-testid=bom-lines]").text();
    expect(view).toContain("X001 鋼料");
    expect(view).toContain("5%");
    expect(wrapper.get("[data-testid=bom-verb-copy]").text()).toBe("複製成新版本");
    await wrapper.get("[data-testid=bom-verb-copy]").trigger("click");
    await settle();
    expect(header(callsTo(fetchMock, `${BOM}/b1/copy`)[0], "If-Match-Record")).toBe("2");
    expect(router.currentRoute.value.path).toBe("/erp/manufacturing/boms/b2");
    // 複製出的新版本是草稿，可以編輯
    expect((wrapper.get("[data-testid=bom-line-qty-0]").element as HTMLInputElement).value).toBe("2");
  });

  it("cycle error shows path", async () => {
    stubApi(
      mfg("owner", {
        [`${BOM}/b1`]: bom({ lines: [X_LINE] }),
        [`POST ${BOM}/b1/activate`]: err(422, "bom_cycle", "BOM 形成循環：X001 鋼料 → F001 支架 → S001 半成品 → X001 鋼料。請移除其中一項用料", {
          path: [
            { item_id: "i-x", code: "X001", name: "鋼料" },
            { item_id: "i-f", code: "F001", name: "支架" },
            { item_id: "i-s", code: "S001", name: "半成品" },
            { item_id: "i-x", code: "X001", name: "鋼料" },
          ],
        }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/boms/b1");
    await wrapper.get("[data-testid=bom-primary]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=bom-cycle]").text()).toBe("X001 鋼料 → F001 支架 → S001 半成品 → X001 鋼料");
    expect(wrapper.get("[data-testid=bom-error]").text()).toContain("請移除其中一項用料");
  });

  it("explode tree recalculates and hides cost when the backend omits cost keys", async () => {
    const node = (code: string, name: string, qty: string, level: number, children: unknown[] = []) => ({
      item_id: `i-${code}`,
      code,
      name,
      unit: "個",
      qty,
      level,
      bom_id: children.length ? `b-${code}` : null,
      bom_version: children.length ? 1 : null,
      children,
    });
    const tree = (q: number) => ({
      root: node("F001", "支架", String(q), 2, [node("S001", "半成品", String(q), 1, [node("X001", "鋼料", String(q * 2), 0)]), node("P001", "螺絲", String(q * 4), 0)]),
      totals: [
        { item_id: "i-X001", code: "X001", name: "鋼料", unit: "個", qty: String(q * 2) },
        { item_id: "i-P001", code: "P001", name: "螺絲", unit: "個", qty: String(q * 4) },
      ],
    });
    const perms = roleView("warehouse", C1, "csrf-view", MFG_MODULES).permissions.filter((p) => p !== "cost:read");
    const fetchMock = stubApi(
      mfg(
        "warehouse",
        {
          "/api/v1/inventory/items/i-F001": { id: "i-F001", code: "F001", name: "支架" },
          [`${BOM}/explode?item_id=i-F001&qty=2`]: tree(2),
          [`${BOM}/explode?item_id=i-F001&qty=5`]: tree(5),
        },
        perms,
      ),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/explode?item_id=i-F001&qty=2");
    expect(wrapper.findAll("[data-testid=explode-node]")).toHaveLength(4);
    expect(wrapper.find("[data-testid=explode-cost-head]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=explode-total-cost-head]").exists()).toBe(false);
    // 收合半成品：底下的鋼料不顯示
    await wrapper.get("[data-testid=explode-toggle-S001]").trigger("click");
    expect(wrapper.findAll("[data-testid=explode-node]")).toHaveLength(3);
    await wrapper.get("[data-testid=explode-toggle-S001]").trigger("click");
    expect(wrapper.findAll("[data-testid=explode-node]")).toHaveLength(4);
    // 改數量即時重算
    await wrapper.get("[data-testid=explode-qty]").setValue("5");
    await wait(350);
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${BOM}/explode?item_id=i-F001&qty=5`)).toBe(true);
    expect(wrapper.get("[data-testid=explode-totals]").text()).toContain("20");
  });

  it("cost columns follow the backend's cost keys, not a frontend permission check", async () => {
    // 成本欄是否出現由後端決定（只有 cost:read 才輸出 `estimated_*` 鍵）；前端不另外查權限。
    const leaf = { item_id: "i-X001", code: "X001", name: "鋼料", unit: "公斤", qty: "2", level: 0, bom_id: null, bom_version: null, children: [] };
    const root = { item_id: "i-F001", code: "F001", name: "支架", unit: "個", qty: "1", level: 1, bom_id: "b1", bom_version: 1 };
    const withKeys = {
      root: { ...root, estimated_unit_cost_minor: 3000, estimated_source: "average", children: [{ ...leaf, estimated_unit_cost_minor: 1500, estimated_source: "average" }] },
      totals: [{ item_id: "i-X001", code: "X001", name: "鋼料", unit: "公斤", qty: "2", estimated_minor: 3000 }],
    };
    const withoutKeys = { root: { ...root, children: [leaf] }, totals: [{ item_id: "i-X001", code: "X001", name: "鋼料", unit: "公斤", qty: "2" }] };
    const routes = (body: unknown) => ({ "/api/v1/inventory/items/i-F001": { id: "i-F001", code: "F001", name: "支架" }, [`${BOM}/explode?item_id=i-F001&qty=1`]: body });

    // 沒有 cost:read 的角色，但回應帶了成本鍵 → 照後端顯示
    const noCost = roleView("warehouse", C1, "csrf-view", MFG_MODULES).permissions.filter((p) => p !== "cost:read");
    expect(noCost).not.toContain("cost:read");
    stubApi(mfg("warehouse", routes(withKeys), noCost));
    let { wrapper } = await mountApp("/erp/manufacturing/explode?item_id=i-F001&qty=1");
    expect(wrapper.find("[data-testid=explode-cost-head]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=explode-total-cost-head]").exists()).toBe(true);
    wrapper.unmount();
    document.body.innerHTML = "";

    // 有 cost:read 的角色，但回應沒有成本鍵 → 不顯示
    resetClient();
    const owner = roleView("owner", C1, "csrf-view", MFG_MODULES).permissions;
    expect(owner).toContain("cost:read");
    stubApi(mfg("owner", routes(withoutKeys)));
    ({ wrapper } = await mountApp("/erp/manufacturing/explode?item_id=i-F001&qty=1"));
    expect(wrapper.findAll("[data-testid=explode-node]")).toHaveLength(2);
    expect(wrapper.find("[data-testid=explode-cost-head]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=explode-total-cost-head]").exists()).toBe(false);
  });

  it("explode shows estimated cost and marks purchase price estimates", async () => {
    stubApi(
      mfg("owner", {
        "/api/v1/inventory/items/i-F001": { id: "i-F001", code: "F001", name: "支架" },
        [`${BOM}/explode?item_id=i-F001&qty=1`]: {
          root: {
            item_id: "i-F001", code: "F001", name: "支架", unit: "個", qty: "1", level: 1, bom_id: "b1", bom_version: 1,
            estimated_unit_cost_minor: null, estimated_source: null,
            children: [{ item_id: "i-X001", code: "X001", name: "鋼料", unit: "公斤", qty: "2", level: 0, bom_id: null, bom_version: null, children: [], estimated_unit_cost_minor: 1500, estimated_source: "purchase_price" }],
          },
          totals: [{ item_id: "i-X001", code: "X001", name: "鋼料", unit: "公斤", qty: "2", estimated_minor: 3000 }],
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/explode?item_id=i-F001&qty=1");
    expect(wrapper.find("[data-testid=explode-cost-head]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=explode-cost-X001]").text()).toContain("暫估");
    expect(wrapper.get("[data-testid=explode-totals]").text()).toContain("30");
  });
});
