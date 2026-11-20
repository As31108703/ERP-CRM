import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { migBase, migStatus, PAGE, reconciliation } from "./migrationHarness";
import { groupSteps, nextMonthFirst } from "../src/modules/migration/production/migrationApi";

beforeEach(() => {
  resetClient();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

describe("migration wizard", () => {
  it("steps reflect status", async () => {
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ row_version: 2 }, {
          "migration.warehouse": { status: "done", batches: [{ id: "bw", status: "committed", rows: 2, committed_at: "2026-11-20T02:00:00Z", voided: false }] },
          "migration.item": { status: "skipped", skipped: true },
          "migration.opening_stock": { batches: [{ id: "bs", status: "committed", rows: 5, committed_at: "2026-11-20T02:00:00Z", voided: true }, { id: "bf", status: "failed", rows: 4, committed_at: null, voided: false }] },
          "migration.receivable": { status: "locked" },
          "migration.payable": { status: "locked" },
          "migration.account": { status: "locked" },
          "migration.account_balance": { status: "locked" },
        }, ),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    expect(wrapper.find("[data-testid=page-migration]").exists()).toBe(true);
    // 11 步：開帳日 + 8 個搬遷步驟 + 核對 + 完成開帳
    const steps = wrapper.findAll(".mig__step");
    expect(steps).toHaveLength(11);
    expect(steps.map((s) => s.find(".mig__title").text())).toEqual([
      "設定開帳日",
      "倉庫",
      "商品（含組合商品組成）",
      "客戶",
      "供應商",
      "期初庫存",
      "期初應收",
      "期初應付",
      "科目期初餘額（含新增科目）",
      "核對",
      "完成開帳",
    ]);
    // 第 1 步的狀態燈顯示目前的開帳日；其他步驟的狀態名稱照登後端的 status_label
    const opening = wrapper.get("[data-testid=mig-step-opening-date]");
    expect(opening.text()).toContain("2026/12/01");
    expect(opening.find(".signal--ok").exists()).toBe(true);
    expect(wrapper.get("[data-testid=mig-step-migration\\.warehouse]").text()).toContain("完成（後端）");
    expect(wrapper.get("[data-testid=mig-step-migration\\.item]").text()).toContain("已略過（後端）");
    expect(wrapper.get("[data-testid=mig-step-migration\\.customer]").text()).toContain("還沒做（後端）");
    expect(wrapper.get("[data-testid=mig-step-migration\\.receivable]").text()).toContain("還沒開放（後端）");

    // 略過的步驟可以取消略過
    await wrapper.get("[data-testid=mig-step-migration\\.item]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=mig-unskip-migration\\.item]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=mig-skip-migration\\.item]").exists()).toBe(false);
    // 附屬的種類有自己的入口
    expect(wrapper.find("[data-testid=mig-upload-migration\\.bundle_line]").exists()).toBe(true);

    // 會計步驟鎖住：說明、沒有上傳按鈕
    await wrapper.get("[data-testid=mig-step-migration\\.account_balance]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-locked-migration\\.account_balance]").text()).toBe("會計模組完成後開放");
    expect(wrapper.find("[data-testid=mig-upload-migration\\.account_balance]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mig-skip-migration\\.account_balance]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=mig-note-control-move]").text()).toContain("系統用途會移到新的子科目");
    expect(wrapper.get("[data-testid=mig-invite-bookkeeper]").attributes("href")).toBe("/company/engagements");

    // 期初庫存：作廢的批次標「已作廢」，寫入失敗是黃色提醒
    await wrapper.get("[data-testid=mig-step-migration\\.opening_stock]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-note-opening-stock]").text()).toBe("開帳前請把工單結案；期初庫存只填原料、半成品、成品。");
    expect(wrapper.get("[data-testid=mig-batch-bs]").text()).toContain("已作廢（後端）");
    expect(wrapper.find("[data-testid=mig-batch-void-bs]").exists()).toBe(false);
    const failed = wrapper.get("[data-testid=mig-batch-bf]");
    expect(failed.text()).toContain("寫入失敗（後端）");
    expect(failed.find(".signal--warn").exists()).toBe(true);
  });

  it("skip posts migration.skip_step then reloads", async () => {
    let skipped = false;
    const fetchMock = stubApi(
      migBase({
        "/api/v1/migration/status": () => json(200, migStatus({ row_version: 2 }, skipped ? { "migration.warehouse": { status: "skipped", skipped: true } } : {})),
        "POST /api/v1/migration/skip": () => {
          skipped = true;
          return json(200, { result: "c1" });
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.warehouse]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=mig-skip-migration\\.warehouse]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/migration/skip")[0])).toEqual({ kind: "migration.warehouse" });
    expect(wrapper.get("[data-testid=mig-step-migration\\.warehouse]").text()).toContain("已略過（後端）");
  });

  it("opening date defaults to next month first", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-12-15T04:00:00Z") });
    const fetchMock = stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ opening_date: "2026-12-01", row_version: 1, opening_status: "not_started" }),
        "POST /api/v1/migration/opening-date": { result: "c1" },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    // 還沒定過開帳日：清單說明還沒設定，並附上目前存著的日期
    expect(wrapper.get("[data-testid=mig-step-opening-date]").text()).toContain("還沒設定（目前 2026/12/01）");
    expect(wrapper.find("[data-testid=mig-step-opening-date] .signal--ok").exists()).toBe(false);
    expect(wrapper.get("[data-testid=mig-opening]").text()).toContain("開帳日當天起的交易在新系統做");
    expect((wrapper.get("[data-testid=mig-opening-input]").element as HTMLInputElement).value).toBe("2027-01-01");
    await wrapper.get("[data-testid=mig-opening-save]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/migration/opening-date");
    expect(bodyOf(call)).toEqual({ opening_date: "2027-01-01" });
    expect(header(call, "If-Match-Record")).toBe("1");
  });

  it("opening date locked shows the reason and no form", async () => {
    // 原因是後端的句子（前端不另存）
    stubApi(migBase({ "/api/v1/migration/status": migStatus({ opening_date_locked: true, opening_date_reason: "開帳日鎖住了（後端）", row_version: 2 }) }));
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-opening-date]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-opening-reason]").text()).toBe("開帳日鎖住了（後端）");
    expect(wrapper.find("[data-testid=mig-opening-input]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=mig-opening-current]").text()).toBe("目前的開帳日：2026/12/01");
  });

  it("reconcile blocks next until clean", async () => {
    const BLOCK = "應收帳款：總帳 120,000，明細合計 100,000，差 20,000";
    let recon = reconciliation({ blockers: [BLOCK], warnings: ["期初庫存批次 #1 寫入失敗，沒有寫入任何資料；需要這份資料的話請重新檢查後再確認"] });
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ row_version: 2 }),
        "/api/v1/migration/reconciliation": () => json(200, recon),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-reconcile]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-recon-blockers]").text()).toBe(BLOCK);
    expect(wrapper.get("[data-testid=mig-recon-warnings]").text()).toContain("寫入失敗");
    expect((wrapper.get("[data-testid=mig-recon-next]").element as HTMLButtonElement).disabled).toBe(true);
    // 統制科目並排、庫存金額以分顯示、帳齡
    const ar = wrapper.get("[data-testid=mig-recon-control-ar]").text();
    expect(ar).toContain("明細合計");
    expect(ar).toContain("總帳統制科目");
    expect(ar).toContain("NT$ 120,000");
    expect(wrapper.get("[data-testid=mig-recon-stock]").text()).toContain("NT$ 12,345.50");
    expect(wrapper.get("[data-testid=mig-recon-ar_aging]").text()).toContain("未到期");
    expect(wrapper.find("[data-testid=mig-recon-trial-balance] .signal--ok").exists()).toBe(true);

    recon = reconciliation();
    await wrapper.get("[data-testid=mig-recon-reload]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=mig-recon-blockers]").exists()).toBe(false);
    const next = wrapper.get("[data-testid=mig-recon-next]");
    expect((next.element as HTMLButtonElement).disabled).toBe(false);
    await next.trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=mig-complete]").exists()).toBe(true);
  });

  it("complete sends If-Match-Record of the opening version", async () => {
    let done = false;
    const fetchMock = stubApi(
      migBase({
        "/api/v1/migration/status": () => json(200, migStatus(done ? { opening_status: "completed", completed_at: "2026-11-20T03:00:00Z", opening_version: 4, row_version: 2 } : { row_version: 2 })),
        "POST /api/v1/migration/complete": () => {
          done = true;
          return json(200, { result: "c1" });
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-complete]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=mig-complete-btn]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/migration/complete");
    expect(bodyOf(call)).toEqual({});
    expect(header(call, "If-Match-Record")).toBe("3");
    expect(wrapper.find("[data-testid=mig-completed]").exists()).toBe(true);
    expect(wrapper.find("[data-testid=mig-reopen]").exists()).toBe(true);
  });

  it("reopen blocked shows links", async () => {
    const MSG = "開帳月已經結算成本，不能重新開帳。數量錯誤請用盤點或調整單，金額錯誤請記帳士做調整傳票";
    const fetchMock = stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ opening_status: "completed", completed_at: "2026-11-20T03:00:00Z", opening_version: 5, row_version: 2 }, { reconcile: { status: "done" }, complete: { status: "done" } }),
        "POST /api/v1/migration/reopen": err(409, "reopen_blocked", MSG, { links: [{ label: "去盤點", path: "/erp/inventory/counts" }, { label: "新增調整傳票", path: "/erp/accounting/vouchers/new" }] }),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-complete]").trigger("click");
    await settle();
    // 沒填原因不送出
    await wrapper.get("[data-testid=mig-reopen]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/migration/reopen")).toHaveLength(0);
    await wrapper.get("[data-testid=mig-reopen-reason]").setValue("期初庫存數量填錯");
    await wrapper.get("[data-testid=mig-reopen]").trigger("submit");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/migration/reopen");
    expect(bodyOf(call)).toEqual({ reason: "期初庫存數量填錯" });
    expect(header(call, "If-Match-Record")).toBe("5");
    expect(wrapper.get("[data-testid=mig-reopen-error]").text()).toContain(MSG);
    const links = wrapper.findAll("[data-testid=mig-reopen-link]");
    expect(links.map((l) => [l.text(), l.attributes("href")])).toEqual([
      ["去盤點", "/erp/inventory/counts"],
      ["新增調整傳票", "/erp/accounting/vouchers/new"],
    ]);
  });

  it("steps the role cannot do are disabled with the backend reason", async () => {
    const REASON = "你的角色不能做這一步，請找老闆或會計（後端）";
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ row_version: 2, opening_date_reason: REASON }, {
          "migration.customer": { writable: false, reason: REASON, batches: [{ id: "bc", status: "checked", rows: 2, committed_at: null, voided: false }] },
          "migration.opening_stock": { writable: true },
          complete: { writable: false, reason: REASON },
        }),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.customer]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=mig-upload-migration\\.customer]").element as HTMLButtonElement).disabled).toBe(true);
    expect((wrapper.get("[data-testid=mig-skip-migration\\.customer]").element as HTMLButtonElement).disabled).toBe(true);
    expect(wrapper.get("[data-testid=mig-reason-migration\\.customer]").text()).toBe(REASON);
    // 下載範本是讀取，照樣可以；不能寫的人也不能打開批次繼續處理
    expect((wrapper.get("[data-testid=mig-template-migration\\.customer]").element as HTMLButtonElement).disabled).toBe(false);
    expect(wrapper.find("[data-testid=mig-batch-open-bc]").exists()).toBe(false);
    await wrapper.get("[data-testid=mig-step-migration\\.opening_stock]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=mig-upload-migration\\.opening_stock]").element as HTMLButtonElement).disabled).toBe(false);
    expect(wrapper.find("[data-testid=mig-reason-migration\\.opening_stock]").exists()).toBe(false);
    // 開帳日與完成開帳也照後端的原因
    await wrapper.get("[data-testid=mig-step-opening-date]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-opening-reason]").text()).toBe(REASON);
    expect((wrapper.get("[data-testid=mig-opening-save]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=mig-step-complete]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=mig-complete-btn]").element as HTMLButtonElement).disabled).toBe(true);
    expect(wrapper.get("[data-testid=mig-complete-reason]").text()).toBe(REASON);
  });

  it("locked step names the module from the backend", async () => {
    stubApi(migBase({ "/api/v1/migration/status": migStatus({ row_version: 2 }) }));
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.supplier]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=mig-locked-migration\\.member]").text()).toBe("零售模組完成後開放");
    // 舊的回應沒有連結
    expect(wrapper.find("[data-testid=mig-locked-link-migration\\.member]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mig-upload-migration\\.member]").exists()).toBe(false);
  });

  it("locked step shows the backend reason and enable link when given", async () => {
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus(
          { row_version: 2 },
          {
            "migration.member": {
              status: "locked",
              writable: false,
              reason: "你的角色不能做這一步，請找老闆、會計或倉管（後端）",
              locked_reason: "要先啟用門市模組（後端）",
              locked_link: { label: "前往啟用模組", to: "/company" },
            },
          },
        ),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.supplier]").trigger("click");
    await settle();
    // 鎖住時照登後端的說明（不是角色權限的說明），並連到啟用模組
    expect(wrapper.get("[data-testid=mig-locked-migration\\.member]").text()).toBe("要先啟用門市模組（後端）");
    const link = wrapper.get("[data-testid=mig-locked-link-migration\\.member]");
    expect(link.text()).toBe("前往啟用模組");
    expect(link.attributes("href")).toBe("/company");
    expect(wrapper.find("[data-testid=mig-reason-migration\\.member]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mig-upload-migration\\.member]").exists()).toBe(false);
  });

  it("after completion step 1 counts as set and batches cannot be reopened", async () => {
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus(
          { opening_status: "completed", completed_at: "2026-11-20T03:00:00Z", row_version: 1, opening_date: "2026-11-01" },
          { "migration.warehouse": { status: "done", batches: [{ id: "bw", status: "checked", rows: 2, committed_at: null, voided: false }] } },
        ),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    expect(wrapper.find("[data-testid=mig-step-opening-date] .signal--ok").exists()).toBe(true);
    await wrapper.get("[data-testid=mig-step-opening-date]").trigger("click");
    await settle();
    // 已定的開帳日照登，不換成下個月 1 號
    expect((wrapper.get("[data-testid=mig-opening-input]").element as HTMLInputElement).value).toBe("2026-11-01");
    await wrapper.get("[data-testid=mig-step-migration\\.warehouse]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=mig-batch-open-bw]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=mig-upload-migration\\.warehouse]").exists()).toBe(false);
  });

  it("picking a step moves focus to its panel", async () => {
    stubApi(migBase({ "/api/v1/migration/status": migStatus({ row_version: 2 }) }));
    const { wrapper } = await mountApp(PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.warehouse]").trigger("click");
    await settle();
    expect(document.activeElement).toBe(wrapper.get("[data-testid=mig-panel]").element);
  });

  it("home shortcut and route need only migration:read", async () => {
    stubApi(migBase({ "/api/v1/migration/status": migStatus({ row_version: 2 }) }, ["crm"]));
    const { wrapper, router } = await mountApp("/");
    expect(wrapper.find('a[href="/erp/migration"]').exists()).toBe(true);
    await router.push(PAGE);
    await settle();
    expect(router.currentRoute.value.name).toBe("erp-migration");
  });
});

describe("migration helpers", () => {
  it("groups steps by the order number", () => {
    const groups = groupSteps(migStatus().steps as never);
    expect(groups.map((g) => [g.n, g.main.key, g.kinds.length])).toEqual([
      [1, "migration.warehouse", 1],
      [2, "migration.item", 2],
      [3, "migration.customer", 1],
      [4, "migration.supplier", 2],
      [5, "migration.opening_stock", 1],
      [6, "migration.receivable", 1],
      [7, "migration.payable", 1],
      [8, "migration.account_balance", 2],
      [9, "reconcile", 1],
      [10, "complete", 1],
    ]);
  });

  it("next month first uses Taipei time", () => {
    // 臺北 2027-01-01 00:30（UTC 還是 12 月 31 日）
    expect(nextMonthFirst(new Date("2026-12-31T16:30:00Z"))).toBe("2027-02-01");
    expect(nextMonthFirst(new Date("2026-12-15T04:00:00Z"))).toBe("2027-01-01");
  });
});
