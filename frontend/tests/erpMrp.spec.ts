import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, err } from "./erpDocHarness";
import { C1, MFG_MODULES, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const RUNS = "/api/v1/manufacturing/mrp/runs";

function mfg(role: Parameters<typeof roleView>[0], over: Record<string, unknown> = {}) {
  return base(role, { "/api/v1/workspace/view": roleView(role, C1, "csrf-view", MFG_MODULES), ...over });
}

/** 後端的補貨方式名稱（`items.REPLENISH_LABELS`），每列都帶 `kind_label`。 */
const KIND_LABELS: Record<string, string> = { buy: "外購", make: "自製", subcontract: "委外加工" };

function line(id: string, kind: string, over: Record<string, unknown> = {}) {
  return {
    id,
    kind,
    kind_label: KIND_LABELS[kind] ?? kind,
    item_id: `i-${id}`,
    code: id.toUpperCase(),
    name: `商品${id}`,
    unit: "件",
    qty: "8.0000",
    due_date: "2026-11-20",
    release_date: "2026-11-18",
    late: false,
    supplier_id: null,
    supplier_name: null,
    reason: `訂單 SO-202611-0001 需要 10 件，現有 2 件，在途 0 件（${id}）`,
    drafts: [],
    converted: null,
    ...over,
  };
}

function run(lines: unknown[], over: Record<string, unknown> = {}) {
  return { run: { id: "run1", run_at: "2026-11-05T02:00:00Z", run_by_name: "老闆", stale: false, lines, ...over } };
}

/** 依呼叫次數回應不同的內容（計算或轉單後重新讀取會拿到新結果）。 */
function sequence(...bodies: unknown[]) {
  let n = 0;
  return () => new Response(JSON.stringify(bodies[Math.min(n++, bodies.length - 1)]), { status: 200, headers: { "Content-Type": "application/json" } });
}

describe("erp manufacturing mrp", () => {
  it("run then two cards with reasons", async () => {
    const lines = [line("x", "buy", { supplier_id: "s1", supplier_name: "鋼鐵行" }), line("f", "make"), line("s", "subcontract")];
    const fetchMock = stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: sequence({ run: null }, run(lines)),
        [`POST ${RUNS}`]: { result: "run1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.find("[data-testid=mrp-empty]").exists()).toBe(true);
    await wrapper.get("[data-testid=mrp-run]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, RUNS)).toHaveLength(1);
    expect(callsTo(fetchMock, `${RUNS}/latest`, "GET")).toHaveLength(2);
    const buy = wrapper.get("[data-testid=mrp-card-buy]");
    const make = wrapper.get("[data-testid=mrp-card-make]");
    expect(buy.text()).toContain("要買什麼");
    expect(buy.find("[data-testid=mrp-line-x]").exists()).toBe(true);
    expect(buy.find("[data-testid=mrp-line-f]").exists()).toBe(false);
    expect(make.text()).toContain("要做什麼");
    expect(make.find("[data-testid=mrp-line-f]").exists()).toBe(true);
    expect(make.find("[data-testid=mrp-line-s]").exists()).toBe(true);
    // 委外列標後端的種類名稱（kind_label），自製列不標
    expect(make.get("[data-testid=mrp-line-s]").find("[data-testid=mrp-subcontract]").text()).toBe("委外加工");
    expect(make.get("[data-testid=mrp-line-f]").find("[data-testid=mrp-subcontract]").exists()).toBe(false);
    // reason 原文顯示
    expect(buy.get("[data-testid=mrp-reason]").text()).toBe("訂單 SO-202611-0001 需要 10 件，現有 2 件，在途 0 件（x）");
    const row = buy.get("[data-testid=mrp-line-x]").text();
    expect(row).toContain("X 商品x");
    expect(row).toContain("8 件");
    expect(row).toContain("建議下單日 2026-11-18");
    expect(row).toContain("需要日 2026-11-20");
  });

  it("convert selected lines", async () => {
    const before = [line("x", "buy", { supplier_id: "s1" }), line("f", "make"), line("s", "subcontract"), line("d", "make", { converted: { kind: "mfg_work_order", id: "wo9", doc_no: "WO-202611-0009" } })];
    const after = before.map((l) =>
      l.id === "x" ? { ...l, converted: { kind: "pur_order", id: "po1", doc_no: "PO-202611-0001" } } : l.id === "f" ? { ...l, converted: { kind: "mfg_work_order", id: "wo1", doc_no: "WO-202611-0001" } } : l,
    );
    const fetchMock = stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: sequence(run(before), run(after)),
        [`POST ${RUNS}/run1/convert`]: { result: "po1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    // 已轉單的列不能勾選並顯示單號連結
    const converted = wrapper.get("[data-testid=mrp-line-d]");
    expect((converted.get("[data-testid=mrp-pick-d]").element as HTMLInputElement).disabled).toBe(true);
    expect(converted.get("[data-testid=mrp-converted]").text()).toContain("WO-202611-0009");
    expect(converted.get("[data-testid=mrp-converted] a").attributes("href")).toBe("/erp/manufacturing/work-orders/wo9");
    expect((wrapper.get("[data-testid=mrp-convert]").element as HTMLButtonElement).disabled).toBe(true);

    await wrapper.get("[data-testid=mrp-pick-x]").setValue(true);
    await wrapper.get("[data-testid=mrp-pick-f]").setValue(true);
    expect(wrapper.get("[data-testid=mrp-convert]").text()).toContain("2 項");
    await wrapper.get("[data-testid=mrp-convert]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, `${RUNS}/run1/convert`)[0])).toEqual({ line_ids: ["x", "f"] });
    expect(wrapper.get("[data-testid=mrp-line-x]").get("[data-testid=mrp-converted]").text()).toContain("PO-202611-0001");
    expect(wrapper.get("[data-testid=mrp-line-x]").get("[data-testid=mrp-converted] a").attributes("href")).toBe("/erp/purchasing/orders/po1");
    expect((wrapper.get("[data-testid=mrp-pick-x]").element as HTMLInputElement).disabled).toBe(true);
    expect(wrapper.get("[data-testid=mrp-done] a").attributes("href")).toBe("/erp/purchasing/orders/po1");
  });

  it("supplier_required highlights items", async () => {
    stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: run([line("x", "buy"), line("y", "buy", { supplier_id: "s1" })]),
        [`POST ${RUNS}/run1/convert`]: err(422, "supplier_required", "請先替這些商品設定預設供應商：X 商品x", { items: [{ item_id: "i-x", code: "X", name: "商品x" }] }),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    await wrapper.get("[data-testid=mrp-pick-x]").setValue(true);
    await wrapper.get("[data-testid=mrp-pick-y]").setValue(true);
    await wrapper.get("[data-testid=mrp-convert]").trigger("click");
    await settle();
    const x = wrapper.get("[data-testid=mrp-line-x]");
    expect(x.classes()).toContain("mrp-row--bad");
    expect(x.find("[data-testid=mrp-supplier-missing]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=mrp-line-y]").classes()).not.toContain("mrp-row--bad");
    // 後端訊息原文顯示，不另外改寫
    expect(wrapper.get("[data-testid=mrp-error]").text()).toBe("請先替這些商品設定預設供應商：X 商品x");
    expect(wrapper.text()).not.toContain("supplier_required");
    // 標紅的列可以直接到商品頁（以編號搜尋）設定預設供應商
    expect(x.get("[data-testid=mrp-item-link-x]").attributes("href")).toBe("/erp/items?q=X");
  });

  it("stale run banner", async () => {
    stubApi(mfg("owner", { [`${RUNS}/latest`]: run([line("x", "buy")], { stale: true }) }));
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.get("[data-testid=mrp-stale]").text()).toBe("庫存或訂單在計算後有變動，建議重新計算。");
  });

  it("no stale banner on a fresh run", async () => {
    stubApi(mfg("owner", { [`${RUNS}/latest`]: run([line("x", "buy")]) }));
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.find("[data-testid=mrp-stale]").exists()).toBe(false);
  });

  it("late and drafts hints", async () => {
    stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: run([
          line("f", "make", { late: true, drafts: [{ kind: "mfg_work_order", doc_no: "WO-202611-0003" }, { kind: "mfg_work_order", doc_no: "WO-202611-0004" }] }),
          line("x", "buy"),
        ]),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    const f = wrapper.get("[data-testid=mrp-line-f]");
    expect(f.get("[data-testid=mrp-late]").text()).toBe("已落後");
    expect(f.get("[data-testid=mrp-drafts]").text()).toBe("已有草稿 WO-202611-0003、WO-202611-0004，下達或確認後才會計入");
    const x = wrapper.get("[data-testid=mrp-line-x]");
    expect(x.find("[data-testid=mrp-late]").exists()).toBe(false);
    expect(x.find("[data-testid=mrp-drafts]").exists()).toBe(false);
  });

  it("stale convert shows the backend message and reloads", async () => {
    const fetchMock = stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: run([line("x", "buy", { supplier_id: "s1" })]),
        [`POST ${RUNS}/run1/convert`]: err(409, "mrp_run_stale", "已有更新的計算結果，請改用最新的建議轉單。"),
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    await wrapper.get("[data-testid=mrp-pick-x]").setValue(true);
    await wrapper.get("[data-testid=mrp-convert]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mrp-error]").text()).toContain("已有更新的計算結果");
    expect(callsTo(fetchMock, `${RUNS}/latest`, "GET")).toHaveLength(2);
  });

  it("read-only roles see suggestions without run or convert", async () => {
    stubApi(mfg("accountant", { [`${RUNS}/latest`]: run([line("x", "buy")]) }));
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.find("[data-testid=mrp-line-x]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=mrp-run]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mrp-convert]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mrp-pick-x]").exists()).toBe(false);
  });

  it("read-only roles get an empty text without the run button", async () => {
    stubApi(mfg("accountant", { [`${RUNS}/latest`]: { run: null } }));
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    const empty = wrapper.get("[data-testid=mrp-empty]").text();
    expect(empty).not.toContain("按「計算」看看");
    expect(empty).toContain("請有生產權限的同事");
  });

  it("unknown kinds go to a labelled card and cannot be picked; select all picks the rest", async () => {
    const lines = [
      line("x", "buy", { supplier_id: "s1", supplier_name: "鋼鐵行" }),
      line("f", "make"),
      line("s", "subcontract"),
      line("c", "converted_kind", { kind_label: "新的補貨方式（後端）" }),
      line("d", "make", { converted: { kind: "mfg_work_order", id: "w9", doc_no: "WO-202611-0009" } }),
    ];
    const fetchMock = stubApi(
      mfg("owner", {
        [`${RUNS}/latest`]: run(lines),
        [`POST ${RUNS}/run1/convert`]: { result: "p1" },
      }),
    );
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.get("[data-testid=mrp-card-buy]").find("[data-testid=mrp-line-c]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=mrp-card-make]").find("[data-testid=mrp-line-c]").exists()).toBe(false);
    const other = wrapper.get("[data-testid=mrp-card-other]");
    expect(other.get("[data-testid=mrp-line-c]").get("[data-testid=mrp-kind]").text()).toBe("新的補貨方式（後端）");
    expect((wrapper.get("[data-testid=mrp-pick-c]").element as HTMLInputElement).disabled).toBe(true);

    await wrapper.get("[data-testid=mrp-pick-all]").trigger("click");
    expect(wrapper.get("[data-testid=mrp-pick-all]").text()).toBe("全部取消");
    expect(wrapper.get("[data-testid=mrp-convert]").text()).toContain("3 項");
    await wrapper.get("[data-testid=mrp-convert]").trigger("click");
    await settle();
    const [post] = callsTo(fetchMock, `${RUNS}/run1/convert`);
    expect(bodyOf(post)).toEqual({ line_ids: ["x", "f", "s"] });
  });

  it("no other card when every kind is known", async () => {
    stubApi(mfg("owner", { [`${RUNS}/latest`]: run([line("x", "buy"), line("f", "make")]) }));
    const { wrapper } = await mountApp("/erp/manufacturing/mrp");
    expect(wrapper.find("[data-testid=mrp-card-other]").exists()).toBe(false);
  });
});
