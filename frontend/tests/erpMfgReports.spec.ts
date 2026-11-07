import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { base, err } from "./erpDocHarness";
import { C1, MFG_MODULES, roleView } from "./prodHarness";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

const WIP = "/api/v1/manufacturing/wip-ledger";
const DAILY = "/api/v1/manufacturing/daily-report";

function mfg(role: Parameters<typeof roleView>[0], over: Record<string, unknown> = {}) {
  return base(role, { "/api/v1/workspace/view": roleView(role, C1, "csrf-view", MFG_MODULES), ...over });
}

const cols = (material: number, labor = 0, overhead = 0, subcontract = 0) => ({ material, labor, overhead, subcontract });
const WIP_ROWS = {
  rows: [
    { yyyymm: "202611", work_order_id: "wo-f", doc_no: "WO-202611-0002", item_name: "支架", open: cols(0), in: cols(134000, 20000, 10000), out: cols(96000, 20000, 10000), loss_minor: 0, end: cols(38000) },
    { yyyymm: "202612", work_order_id: "wo-f", doc_no: "WO-202611-0002", item_name: "支架", open: cols(38000), in: cols(76000, 10000, 0, 30000), out: cols(114000, 10000, 0, 30000), loss_minor: 0, end: cols(0) },
  ],
  footnote: "金額單位為元；料、工、費、委外分別是直接材料、直接人工、製造費用、委外加工費。只列已結算的月份。（後端）",
};

/** 日報表的欄位說明由後端給（`daily_report.FOOTNOTE`），前端不另存一份。 */
const DAILY_NOTE = "本報表欄位依一般實務設計，法定格式未查到明確規定。（後端）";

const DAYS = {
  days: [
    {
      date: "2026-11-03",
      rows: [
        { work_order_id: "wo-s", doc_no: "WO-202611-0001", item_id: "i-s", item_name: "半成品", issued: [{ item_id: "i-x", name: "鋼料", qty: "20.0000", unit: "公斤" }], sent: [], returned: [], fg_qty: "0", labor_hours: null },
      ],
    },
    {
      date: "2026-11-04",
      rows: [
        { work_order_id: "wo-s", doc_no: "WO-202611-0001", item_id: "i-s", item_name: "半成品", issued: [], sent: [], returned: [{ item_id: "i-x", name: "鋼料", qty: "1.5000", unit: "公斤" }], fg_qty: "10.0000", labor_hours: "6.00" },
        { work_order_id: "wo-f", doc_no: "WO-202611-0002", item_id: "i-f", item_name: "支架", issued: [{ item_id: "i-s", name: "半成品", qty: "4", unit: "個" }, { item_id: "i-x", name: "鋼料", qty: "4", unit: "公斤" }], sent: [], returned: [], fg_qty: "4", labor_hours: "2.00" },
      ],
    },
  ],
  footnote: DAILY_NOTE,
};

function stubDownload(): void {
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
}

describe("erp manufacturing reports", () => {
  it("wip ledger columns and xlsx link", async () => {
    const Q = "from=202611&to=202612";
    const fetchMock = stubApi(
      mfg("owner", {
        [`${WIP}?${Q}&format=json`]: WIP_ROWS,
        [`${WIP}?${Q}&format=xlsx`]: () => new Response("x", { status: 200 }),
      }),
    );
    stubDownload();
    const { wrapper } = await mountApp(`/erp/manufacturing/wip-ledger?${Q}`);
    expect(callsTo(fetchMock, `${WIP}?${Q}&format=json`, "GET")).toHaveLength(1);
    const heads = wrapper.findAll("[data-testid=wip-table] th").map((t) => t.text());
    expect(heads).toEqual(["月份", "工單", "商品", "期初", "本月投入", "轉出", "生產損失", "期末", "料", "工", "費", "委外"]);
    const rows = wrapper.findAll("[data-testid=wip-row]");
    expect(rows).toHaveLength(2);
    expect(rows[0].text()).toContain("2026 年 11 月");
    expect(rows[0].get("a").attributes("href")).toBe("/erp/manufacturing/work-orders/wo-f");
    expect(rows[0].get("[data-testid=wip-end]").text()).toBe("NT$ 380.00");
    expect(rows[1].text()).toContain("NT$ 300.00"); // 12 月委外投入
    expect(rows[1].get("[data-testid=wip-end]").text()).toBe("NT$ 0.00");
    // 欄位說明照後端的 footnote 原文
    expect(wrapper.get("[data-testid=wip-footnote]").text()).toBe(WIP_ROWS.footnote);
    expect(wrapper.get("[data-testid=wip-print]").attributes("href")).toBe(`/erp/manufacturing/wip-ledger/print?${Q}`);
    await wrapper.get("[data-testid=wip-xlsx]").trigger("click");
    await settle();
    const call = fetchMock.mock.calls.find((c) => c[0] === `${WIP}?${Q}&format=xlsx`);
    expect(call).toBeTruthy();
    expect(new Headers((call![1] as RequestInit).headers).get("X-Company-Id")).toBeTruthy();
  });

  it("wip ledger month inputs become YYYYMM", async () => {
    const fetchMock = stubApi(mfg("owner", { [`${WIP}?from=202611&to=202611&format=json`]: { rows: [], footnote: WIP_ROWS.footnote }, [`${WIP}?from=202610&to=202611&format=json`]: WIP_ROWS }));
    const { wrapper } = await mountApp("/erp/manufacturing/wip-ledger?from=202611&to=202611");
    expect(wrapper.text()).toContain("沒有已結算的工單成本");
    await wrapper.get("[data-testid=wip-from]").setValue("2026-10");
    await wrapper.get("[data-testid=wip-search]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, `${WIP}?from=202610&to=202611&format=json`, "GET")).toHaveLength(1);
    expect(wrapper.findAll("[data-testid=wip-row]")).toHaveLength(2);
  });

  it("wip ledger print calls window.print", async () => {
    const print = vi.fn();
    vi.stubGlobal("print", print);
    stubApi(mfg("owner", { [`${WIP}?from=202611&to=202612&format=json`]: WIP_ROWS }));
    const { wrapper } = await mountApp("/erp/manufacturing/wip-ledger/print?from=202611&to=202612");
    const sheet = wrapper.get("[data-testid=wip-print-sheet]").text();
    expect(sheet).toContain("在製品明細帳");
    expect(sheet).toContain("2026 年 11 月 至 2026 年 12 月");
    expect(wrapper.get("[data-testid=wip-print-footnote]").text()).toBe(WIP_ROWS.footnote);
    await wrapper.get("[data-testid=wip-print-button]").trigger("click");
    expect(print).toHaveBeenCalled();
  });

  it("daily report groups by date", async () => {
    const Q = "from=2026-11-03&to=2026-11-04";
    const fetchMock = stubApi(
      mfg("warehouse", {
        [`${DAILY}?${Q}&format=json`]: DAYS,
        [`${DAILY}?${Q}&format=xlsx`]: () => new Response("x", { status: 200 }),
      }),
    );
    stubDownload();
    const { wrapper } = await mountApp(`/erp/manufacturing/daily-report?${Q}`);
    const d3 = wrapper.get("[data-testid=daily-day-2026-11-03]");
    const d4 = wrapper.get("[data-testid=daily-day-2026-11-04]");
    expect(d3.findAll("[data-testid=daily-row]")).toHaveLength(1);
    expect(d4.findAll("[data-testid=daily-row]")).toHaveLength(2);
    expect(d3.get("[data-testid=daily-issued]").text()).toBe("鋼料 20 公斤");
    const [s, f] = d4.findAll("[data-testid=daily-row]");
    expect(s.get("[data-testid=daily-returned]").text()).toBe("鋼料 1.5 公斤");
    expect(s.text()).toContain("10");
    expect(s.text()).toContain("6");
    expect(f.get("[data-testid=daily-issued]").text()).toBe("半成品 4 個、鋼料 4 公斤");
    expect(f.get("a").attributes("href")).toBe("/erp/manufacturing/work-orders/wo-f");
    expect(wrapper.get("[data-testid=daily-footnote]").text()).toBe(DAILY_NOTE);
    expect(wrapper.get("[data-testid=daily-print]").attributes("href")).toBe(`/erp/manufacturing/daily-report/print?${Q}`);
    await wrapper.get("[data-testid=daily-xlsx]").trigger("click");
    await settle();
    expect(fetchMock.mock.calls.some((c) => c[0] === `${DAILY}?${Q}&format=xlsx`)).toBe(true);
  });

  it("daily report shows subcontract sends as their own column", async () => {
    const Q = "from=2026-11-05&to=2026-11-05";
    const days = {
      days: [
        {
          date: "2026-11-05",
          rows: [
            { work_order_id: "wo-p", doc_no: "WO-202611-0003", item_id: "i-p", item_name: "電鍍件", issued: [], sent: [{ item_id: "i-x", name: "鋼料", qty: "3.0000", unit: "公斤" }], returned: [], fg_qty: "0", labor_hours: null },
          ],
        },
      ],
    };
    stubApi(mfg("owner", { [`${DAILY}?${Q}&format=json`]: days }));
    const { wrapper } = await mountApp(`/erp/manufacturing/daily-report?${Q}`);
    const heads = wrapper.findAll("th").map((t) => t.text());
    expect(heads.indexOf("發料到協力廠")).toBe(heads.indexOf("領料") + 1);
    expect(heads.indexOf("退料")).toBe(heads.indexOf("發料到協力廠") + 1);
    expect(wrapper.get("[data-testid=daily-sent]").text()).toBe("鋼料 3 公斤");
    expect(wrapper.get("[data-testid=daily-issued]").text()).toBe("");

    // 列印版面也有同一欄
    const { wrapper: printed } = await mountApp(`/erp/manufacturing/daily-report/print?${Q}`);
    const sheet = printed.get("[data-testid=daily-print-sheet]");
    expect(sheet.findAll("th").map((t) => t.text())).toContain("發料到協力廠");
    expect(sheet.text()).toContain("鋼料 3 公斤");
  });

  it("daily report and wip ledger reject from later than to without calling the backend", async () => {
    const fetchMock = stubApi(mfg("owner", {}));
    const { wrapper } = await mountApp("/erp/manufacturing/daily-report?from=2026-11-05&to=2026-11-04");
    expect(wrapper.get("[data-testid=daily-error]").text()).toBe("「從」不能晚於「到」，請調整查詢區間。");
    expect(fetchMock.mock.calls.some((c) => String(c[0]).startsWith(DAILY))).toBe(false);

    const { wrapper: wip } = await mountApp("/erp/manufacturing/wip-ledger?from=202612&to=202611");
    expect(wip.get("[data-testid=wip-error]").text()).toBe("「從」不能晚於「到」，請調整查詢區間。");
    expect(fetchMock.mock.calls.some((c) => String(c[0]).startsWith(WIP))).toBe(false);
  });

  it("daily report range too long shows the backend message", async () => {
    stubApi(mfg("owner", { [`${DAILY}?from=2026-01-01&to=2026-11-04&format=json`]: err(422, "payload_invalid", "日期區間最多 92 天，請縮短區間。") }));
    const { wrapper } = await mountApp("/erp/manufacturing/daily-report?from=2026-01-01&to=2026-11-04");
    expect(wrapper.get("[data-testid=daily-error]").text()).toContain("最多 92 天");
    expect(wrapper.text()).not.toContain("payload_invalid");
  });

  it("daily report print has the footnote and calls window.print", async () => {
    const print = vi.fn();
    vi.stubGlobal("print", print);
    stubApi(mfg("owner", { [`${DAILY}?from=2026-11-03&to=2026-11-04&format=json`]: DAYS }));
    const { wrapper } = await mountApp("/erp/manufacturing/daily-report/print?from=2026-11-03&to=2026-11-04");
    const sheet = wrapper.get("[data-testid=daily-print-sheet]");
    expect(sheet.text()).toContain("2026-11-03");
    expect(sheet.text()).toContain("2026-11-04");
    expect(sheet.get("[data-testid=daily-print-footnote]").text()).toBe(DAILY_NOTE);
    await wrapper.get("[data-testid=daily-print-button]").trigger("click");
    expect(print).toHaveBeenCalled();
  });

  it("nav shows the new pages by permission", async () => {
    const { ERP_NAV, erpNavGroups } = await import("../src/modules/shared/production/routes");
    const keys = (role: Parameters<typeof roleView>[0]) =>
      erpNavGroups(ERP_NAV, { modules: MFG_MODULES, permissions: roleView(role, C1, "csrf-view", MFG_MODULES).permissions }).flatMap((g) => g.items.map((i) => i.key));
    expect(keys("warehouse")).toEqual(expect.arrayContaining(["erp-mfg-mrp", "erp-mfg-daily-report"]));
    expect(keys("warehouse")).not.toContain("erp-mfg-wip-ledger");
    expect(keys("bookkeeper")).toContain("erp-mfg-wip-ledger");
  });
});
