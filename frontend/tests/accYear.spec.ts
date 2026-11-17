import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { hold } from "./quiet";
import { ACC_MODULES, C1, roleView } from "./prodHarness";
import "../src/modules/accounting/production/YearClosePage.vue";
import "../src/modules/accounting/production/ArchivesPage.vue";
import "../src/modules/accounting/production/RecurringPage.vue";
import "../src/modules/accounting/production/ClosingListPage.vue";

beforeEach(() => {
  resetClient();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/accounting";
const FY = "2025";
const PAGE = `${API}/years/${FY}`;
const RETENTION = { vouchers_until: "2030-12-31", books_until: "2035-12-31" };
const RETENTION_TEXT = "憑證保存至 2030-12-31、帳簿保存至 2035-12-31";

function base(role: Parameters<typeof roleView>[0] = "bookkeeper", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", ACC_MODULES),
    "/api/v1/erp/options": { item_types: [] },
    ...over,
  };
}

type Obj = Record<string, unknown>;
const step = (key: string, title: string, status: string, over: Obj = {}): Obj => ({
  key,
  title,
  why: `${title}的原因（後端）`,
  status,
  status_label: `${status}（後端）`,
  required: true,
  summary: `${title}的狀況（後端）`,
  reasons: [],
  fix: null,
  ack: null,
  ...over,
});

const PREVIEW = {
  columns: [
    { key: "account", label: "科目（後端）", numeric: false },
    { key: "debit", label: "借方（後端）", numeric: true },
    { key: "credit", label: "貸方（後端）", numeric: true },
  ],
  rows: [
    { cells: { account: "4111 銷貨收入", debit: 500000, credit: null } },
    { cells: { account: "3353 本期損益", debit: null, credit: 85000 } },
  ],
};

function year(over: Obj = {}): Obj {
  return {
    fiscal_year: 2025,
    fiscal_year_label: "2025 年度（後端）",
    status: "open",
    status_label: "還沒年結（後端）",
    closed_at: null,
    retention: RETENTION,
    archive_ready: false,
    archive_file_name: "04595257_2025_年度封存包（後端）.zip",
    steps: [
      step("months", "12 個月份都已結帳", "done"),
      step("adjustments", "決算調整都已過帳", "warn", { reasons: [{ text: "本年度還沒有記折舊（後端）", link: null }] }),
      step("preview", "預覽結帳分錄", "todo"),
      step("confirm", "確認", "todo"),
    ],
    preview: PREVIEW,
    ready: true,
    actions: [{ verb: "close", label: "年結（後端）" }],
    ...over,
  };
}

describe("year close", () => {
  it("year close steps and archive retention", async () => {
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:x"), revokeObjectURL: vi.fn() }));
    let closed = false;
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: () =>
          json(
            200,
            closed
              ? year({ status: "closed", status_label: "已年結（後端）", archive_ready: true, actions: [{ verb: "reopen", label: "重新開啟年度（後端）" }] })
              : year(),
          ),
        [`POST ${PAGE}/close`]: () => {
          closed = true;
          return json(200, { result: null });
        },
        [`${PAGE}/archive.zip`]: () => new Response(new Blob(["zip"]), { status: 200 }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/year-close/${FY}`);
    // 四步，各自說明為什麼要做，狀態用後端的名稱
    expect(wrapper.findAll("[data-testid^=year-steps-step-]")).toHaveLength(4);
    expect(wrapper.get("[data-testid=year-steps-status-adjustments]").text()).toBe("warn（後端）");
    expect(wrapper.get("[data-testid=year-steps-reasons-adjustments]").text()).toContain("本年度還沒有記折舊（後端）");
    // 結帳分錄預覽在第 3 步，欄名來自後端
    const preview = wrapper.get("[data-testid=year-steps-step-preview] [data-testid=year-preview]");
    expect(preview.text()).toContain("借方（後端）");
    expect(preview.text()).toContain("500,000");
    expect(preview.text()).toContain("85,000");
    // 年結前沒有封存包下載
    expect(wrapper.find("[data-testid=year-archive]").exists()).toBe(false);
    await wrapper.get("[data-testid=year-close]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/close`)).toHaveLength(1);
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/close`)[0])).toEqual({});
    // 年結後：封存包下載與保存年限
    expect(wrapper.get("[data-testid=year-status]").text()).toBe("已年結（後端）");
    expect(wrapper.get("[data-testid=year-retention]").text()).toBe(RETENTION_TEXT);
    expect(wrapper.find("[data-testid=year-close]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=year-reopen]").text()).toBe("重新開啟年度（後端）");
    await wrapper.get("[data-testid=year-archive-download]").trigger("click");
    await settle();
    const [dl] = callsTo(fetchFn, `${PAGE}/archive.zip`, "GET");
    expect(dl).toBeDefined();
    expect(header(dl, "X-Company-Id")).toBe(C1);

    // 年度封存清單
    wrapper.unmount();
    document.body.innerHTML = "";
    resetClient();
    const fn2 = stubApi(
      base("bookkeeper", {
        [`${API}/archives`]: {
          items: [
            { fiscal_year: 2025, fiscal_year_label: "2025 年度（後端）", status: "closed", status_label: "已年結（後端）", closed_at: "2026-02-20T02:00:00Z", retention: RETENTION, archive_ready: true, archive_file_name: "2025.zip" },
            { fiscal_year: 2026, fiscal_year_label: "2026 年度（後端）", status: "open", status_label: "還沒年結（後端）", closed_at: null, retention: { vouchers_until: "2031-12-31", books_until: "2036-12-31" }, archive_ready: false, archive_file_name: "2026.zip" },
          ],
          actions: [
            { verb: "export_all", label: "匯出全部年度封存包（後端）", file_name: "04595257_全部年度封存包.zip" },
            { verb: "manual", label: "下載會計作業說明（後端）", file_name: "04595257_會計作業說明.pdf" },
          ],
        },
        [`POST ${API}/archives/export-all`]: () => json(200, { result: "exp1" }),
        [`${API}/archives/exports/exp1`]: () => new Response(new Blob(["zip"]), { status: 200 }),
        [`${API}/archives/manual.pdf`]: () => new Response(new Blob(["%PDF"]), { status: 200 }),
        [`${API}/years/2025/archive.zip`]: () => new Response(new Blob(["zip"]), { status: 200 }),
      }),
    );
    // 下載檔名照後端（帶公司統一編號，T22 R-m2）
    const names: string[] = [];
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      names.push(this.download);
    });
    const second = await mountApp("/erp/accounting/archives");
    expect(second.wrapper.get("[data-testid=archive-retention-2025]").text()).toBe(RETENTION_TEXT);
    expect(second.wrapper.find("[data-testid=archive-download-2025]").exists()).toBe(true);
    expect(second.wrapper.find("[data-testid=archive-download-2026]").exists()).toBe(false);
    await second.wrapper.get("[data-testid=archive-download-2025]").trigger("click");
    await settle();
    expect(callsTo(fn2, `${API}/years/2025/archive.zip`, "GET")).toHaveLength(1);
    await second.wrapper.get("[data-testid=archives-export-all]").trigger("click");
    await settle();
    expect(callsTo(fn2, `${API}/archives/export-all`)).toHaveLength(1);
    expect(callsTo(fn2, `${API}/archives/exports/exp1`, "GET")).toHaveLength(1);
    await second.wrapper.get("[data-testid=archives-manual]").trigger("click");
    await settle();
    expect(callsTo(fn2, `${API}/archives/manual.pdf`, "GET")).toHaveLength(1);
    expect(names).toEqual(["2025.zip", "04595257_全部年度封存包.zip", "04595257_會計作業說明.pdf"]);
    clickSpy.mockRestore();
  });

  it("close stays disabled until ready and errors are shown verbatim", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: year({ ready: false, steps: [step("months", "12 個月份都已結帳", "blocked", { fix: { label: "去月結（後端）", to: "/erp/accounting/closing" } })] }),
      }),
    );
    const { wrapper, router } = await mountApp(`/erp/accounting/year-close/${FY}`);
    expect(wrapper.get("[data-testid=year-close]").attributes("disabled")).toBeDefined();
    await wrapper.get("[data-testid=year-close]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/close`)).toHaveLength(0);
    await wrapper.get("[data-testid=year-steps-fix-months]").trigger("click");
    await settle();
    expect(router.currentRoute.value.path).toBe("/erp/accounting/closing");
  });

  it("close stays disabled while a step is blocked even when ready", async () => {
    stubApi(base("bookkeeper", { [PAGE]: year({ ready: true, steps: [step("months", "12 個月份都已結帳", "blocked")] }) }));
    const { wrapper } = await mountApp(`/erp/accounting/year-close/${FY}`);
    expect(wrapper.get("[data-testid=year-close]").attributes("disabled")).toBeDefined();
  });

  it("reopen needs a reason", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [PAGE]: year({ status: "closed", archive_ready: true, actions: [{ verb: "reopen", label: "重新開啟年度（後端）" }] }),
        [`POST ${PAGE}/reopen`]: () => json(409, { error: { code: "reopen_not_latest", message: "只能重開最近一個已結的年度（後端）" } }),
      }),
    );
    const { wrapper } = await mountApp(`/erp/accounting/year-close/${FY}`);
    await wrapper.get("[data-testid=year-reopen]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=year-reopen-panel]").trigger("submit");
    await settle();
    expect(callsTo(fetchFn, `${PAGE}/reopen`)).toHaveLength(0);
    await wrapper.get("[data-testid=year-reopen-reason]").setValue("漏記折舊");
    await wrapper.get("[data-testid=year-reopen-panel]").trigger("submit");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${PAGE}/reopen`)[0])).toEqual({ reason: "漏記折舊" });
    expect(wrapper.get("[data-testid=year-error]").text()).toContain("只能重開最近一個已結的年度（後端）");
  });

  it("year list without a year", async () => {
    stubApi(base("bookkeeper", { [`${API}/years`]: [{ fiscal_year: 2025, fiscal_year_label: "2025 年度（後端）", status: "open", status_label: "還沒年結（後端）", closed_at: null, retention: RETENTION, archive_ready: false }] }));
    const { wrapper } = await mountApp("/erp/accounting/year-close");
    expect(wrapper.get("[data-testid=year-2025]").attributes("href")).toBe("/erp/accounting/year-close/2025");
  });
});

describe("recurring vouchers", () => {
  const ITEM = {
    id: "rc1",
    name: "每月折舊",
    summary: "提列折舊 1,000 元（後端）",
    day_of_month: 5,
    next_run_on: "2026-12-05",
    row_version: 3,
    source_voucher: { id: "v7", doc_no: "JV-202611-0007" },
    actions: [
      { verb: "update", label: "修改（後端）" },
      { verb: "archive", label: "停用（後端）" },
    ],
  };

  it("create from a voucher, edit and archive", async () => {
    const fetchFn = stubApi(
      base("bookkeeper", {
        [`${API}/recurring`]: { items: [ITEM], create_actions: [{ verb: "create", label: "建立定期傳票（後端）" }] },
        [`POST ${API}/recurring`]: () => json(200, { result: "rc2" }),
        [`PATCH ${API}/recurring/rc1`]: () => json(200, { result: null }),
        [`POST ${API}/recurring/rc1/archive`]: () => json(200, { result: null }),
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/recurring?from_voucher_id=v7");
    await wrapper.get("[data-testid=recurring-name]").setValue("每月房租");
    await wrapper.get("[data-testid=recurring-day]").setValue("5");
    // 新增與修改同時開著：修改不會改到新增的欄位
    await wrapper.get("[data-testid=recurring-edit-rc1]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=recurring-name]").element as HTMLInputElement).value).toBe("每月房租");
    expect((wrapper.get("[data-testid=recurring-edit-name]").element as HTMLInputElement).value).toBe("每月折舊");
    await wrapper.get("[data-testid=recurring-create-submit]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchFn, `${API}/recurring`)[0])).toEqual({ from_voucher_id: "v7", name: "每月房租", day_of_month: 5 });

    // 修改的面板還開著
    await wrapper.get("[data-testid=recurring-edit-day]").setValue("10");
    await wrapper.get("[data-testid=recurring-edit-submit]").trigger("click");
    await settle();
    const [patch] = callsTo(fetchFn, `${API}/recurring/rc1`, "PATCH");
    expect(bodyOf(patch)).toEqual({ name: "每月折舊", day_of_month: 10 });
    expect(header(patch, "If-Match-Record")).toBe("3");

    // 停用要再確認一次
    await wrapper.get("[data-testid=recurring-archive-rc1]").trigger("click");
    await settle();
    expect(callsTo(fetchFn, `${API}/recurring/rc1/archive`)).toHaveLength(0);
    await wrapper.get("[data-testid=recurring-archive-confirm-rc1]").trigger("click");
    await settle();
    expect(header(callsTo(fetchFn, `${API}/recurring/rc1/archive`)[0], "If-Match-Record")).toBe("3");
  });

  it("no create action: no create form", async () => {
    stubApi(base("bookkeeper", { [`${API}/recurring`]: { items: [{ ...ITEM, actions: [] }], create_actions: [] } }));
    const { wrapper } = await mountApp("/erp/accounting/recurring?from_voucher_id=v7");
    expect(wrapper.find("[data-testid=recurring-create]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=recurring-edit-rc1]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=recurring-archive-rc1]").exists()).toBe(false);
  });

  it("shows a loading line until the list arrives", async () => {
    let release: () => void = () => undefined;
    const gate = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      base("bookkeeper", {
        [`${API}/recurring`]: async () => {
          await gate;
          return json(200, { items: [ITEM], create_actions: [] });
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/accounting/recurring");
    expect(wrapper.get("[data-testid=recurring-loading]").text()).toBe("讀取中…");
    release();
    await settle();
    expect(wrapper.find("[data-testid=recurring-loading]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=recurring-rc1]").exists()).toBe(true);
  });

  it("warnings use the notice style, not an alert", async () => {
    stubApi(base("bookkeeper", { [`${API}/recurring`]: { items: [{ ...ITEM, warnings: [{ code: "recurring_failed", label: "上次沒產生成功（後端）" }] }], create_actions: [] } }));
    const { wrapper } = await mountApp("/erp/accounting/recurring");
    const warn = wrapper.get("[data-testid=recurring-warning-rc1]");
    expect(warn.text()).toBe("上次沒產生成功（後端）");
    expect(warn.attributes("role")).toBe("status");
    expect(warn.classes()).not.toContain("ppage__error");
  });
});
