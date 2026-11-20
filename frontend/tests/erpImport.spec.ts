import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi, waitFor } from "./authHarness";
import { err } from "./erpDocHarness";
import { batchOut, health, installXhr, json, retailBase, uploadFile } from "./erpRetailHarness";
import { GENERIC_PROBLEM, problemText } from "../src/modules/shared/production/importProblems";
import { migBase, migStatus, PAGE as MIG_PAGE } from "./migrationHarness";
import { importPoll } from "../src/modules/shared/production/importPoll";

beforeEach(() => {
  resetClient();
  installXhr();
});
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const PAGE = "/erp/retail/store-sales/import";

describe("import wizard", () => {
  it("first upload maps columns then shows summary", async () => {
    let mapped = false;
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () => json(200, mapped ? batchOut({ summary: { ok: 2, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 4, level: "error", code: "number_invalid", params: { field: "qty", field_label: "數量", column: 2, value: "兩個" }, message: "「數量」應該是數字，看到的是「兩個」", skipped: false }] }) : batchOut({ status: "needs_mapping", mapping: {}, unmapped_required: ["date", "item_key", "qty", "amount"] })),
        "POST /api/v1/imports/batches/b1/mapping": () => {
          mapped = true;
          return json(200, { result: "b1" });
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    const xhr = await uploadFile(wrapper, "b1");
    expect(xhr.url).toBe("/api/v1/imports/store_sale/upload");
    const sent = JSON.parse(xhr.body ?? "{}") as Record<string, unknown>;
    expect(sent.file_name).toBe("sales.csv");
    expect(typeof sent.content_base64).toBe("string");
    expect(sent.params).toEqual({ warehouse_id: "w1", key_type: "barcode" });
    await settle();
    expect(wrapper.find("[data-testid=import-mapping]").exists()).toBe(true);
    // 缺必填欄位時不送出
    await wrapper.get("[data-testid=import-map-save]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=import-error]").text()).toContain("必填的欄位");
    expect(callsTo(fetchMock, "/api/v1/imports/batches/b1/mapping")).toHaveLength(0);
    const pickCol = async (i: number, key: string) => {
      const sel = wrapper.get(`[data-testid=map-col-${i}]`);
      await sel.setValue(key);
    };
    await pickCol(0, "date");
    await pickCol(1, "item_key");
    await pickCol(2, "qty");
    await pickCol(3, "amount");
    await pickCol(4, "payment");
    await wrapper.get("[data-testid=enum-payment-現金]").setValue("cash");
    await wrapper.get("[data-testid=enum-payment-信用卡]").setValue("card");
    await wrapper.get("[data-testid=import-map-save]").trigger("click");
    await settle();
    const [call] = callsTo(fetchMock, "/api/v1/imports/batches/b1/mapping");
    expect(bodyOf(call)).toEqual({
      header_row: 0,
      columns: { date: 0, item_key: 1, qty: 2, amount: 3, payment: 4 },
      enum_values: { payment: { 現金: "cash", 信用卡: "card" } },
    });
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 2 列、有問題 1 列");
    expect(wrapper.get("[data-testid=import-problem-4]").text()).toContain("第 4 列（數量）：「數量」應該是數字，看到的是「兩個」");
    expect((wrapper.get("[data-testid=import-confirm]").element as HTMLButtonElement).disabled).toBe(true);
  });

  it("missing barcode create item then recheck", async () => {
    let rechecked = false;
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () =>
          json(200, rechecked ? batchOut({ summary: { ok: 3, warning: 0, error: 0, existing: 0 } }) : batchOut({ summary: { ok: 2, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 3, level: "error", code: "item_not_found", params: { key: "4710000000000" }, message: "條碼 4710000000000 找不到商品", skipped: false }] })),
        "POST /api/v1/inventory/items": { result: "i9" },
        "POST /api/v1/imports/batches/b1/recheck": () => {
          rechecked = true;
          return json(200, { result: "b1" });
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    expect(wrapper.get("[data-testid=import-problem-3]").text()).toContain("第 3 列（條碼）：條碼 4710000000000 找不到商品");
    await wrapper.get("[data-testid=import-create-item-3]").trigger("click");
    await settle();
    expect((wrapper.get("[data-testid=item-field-barcode]").element as HTMLInputElement).value).toBe("4710000000000");
    await wrapper.get("[data-testid=item-field-name]").setValue("新商品");
    await wrapper.get("[data-testid=item-form]").trigger("submit");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/inventory/items")).toHaveLength(1);
    expect(bodyOf(callsTo(fetchMock, "/api/v1/inventory/items")[0]).barcode).toBe("4710000000000");
    expect(callsTo(fetchMock, "/api/v1/imports/batches/b1/recheck")).toHaveLength(1);
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 3 列、有問題 0 列");
    expect(wrapper.find("[data-testid=import-item-form]").exists()).toBe(false);
  });

  it("skip row posts skip then reloads", async () => {
    let skipped = false;
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () =>
          json(200, skipped ? batchOut({ counts: { total: 3, skipped: 1 }, rows: [{ row_no: 3, level: "error", code: "item_not_found", params: { key: "x" }, skipped: true }] }) : batchOut({ summary: { ok: 2, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 3, level: "error", code: "item_not_found", params: { key: "x" }, skipped: false }] })),
        "POST /api/v1/imports/batches/b1/skip": () => {
          skipped = true;
          return json(200, { result: "b1" });
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    await wrapper.get("[data-testid=import-skip-3]").trigger("click");
    await settle();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/imports/batches/b1/skip")[0])).toEqual({ rows: [3], skip: true });
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 2 列、有問題 0 列");
  });

  it("batch_changed reloads result", async () => {
    let confirmed = false;
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () => json(200, confirmed ? batchOut({ summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 2, level: "error", code: "period_closed", params: { month: "2026年10月" }, skipped: false }] }) : batchOut()),
        "POST /api/v1/imports/batches/b1/confirm": () => {
          confirmed = true;
          return err(409, "batch_changed", "資料在預檢之後有變動", { summary: { ok: 1, warning: 0, error: 1, existing: 0 } })();
        },
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 2 列、有問題 0 列");
    await wrapper.get("[data-testid=import-confirm]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/imports/batches/b1/confirm")).toHaveLength(1);
    expect(wrapper.get("[data-testid=import-notice]").text()).toContain("重新檢查");
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 1 列、有問題 1 列");
    expect(wrapper.text()).not.toContain("period_closed");
  });

  it("no keys file shows hash-only notice", async () => {
    // 後端的 notices 已經帶這句提醒，畫面只顯示一次（不再自己補一份）
    const NO_KEYS = "這份檔案沒有發票號碼或交易序號，系統只能防止同一份檔案重複匯入。";
    stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": batchOut({ notices: [NO_KEYS], summary: { ok: 0, warning: 0, error: 0, existing: 2 }, rows: [{ row_no: 2, level: "existing", code: "duplicate_file", params: {}, skipped: false }, { row_no: 3, level: "existing", code: "duplicate_file", params: {}, skipped: false }] }),
      }),
    );
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    const notices = wrapper.findAll("[data-testid=import-file-notice]");
    expect(notices).toHaveLength(1);
    expect(notices[0].text()).toBe(NO_KEYS);
    expect(wrapper.get("[data-testid=import-existing]").text()).toContain("2 列");
  });

  it("worker paused banner", async () => {
    stubApi(retailBase({ "/api/health": health({ worker_ok: false }) }));
    const { wrapper } = await mountApp(PAGE);
    await settle();
    expect(wrapper.get("[data-testid=worker-paused]").text()).toBe("背景作業暫停中，請聯絡系統管理員。");
  });

  it("worker ok shows no banner", async () => {
    stubApi(retailBase({ "/api/health": health({ worker_ok: true }) }));
    const { wrapper } = await mountApp(PAGE);
    await settle();
    expect(wrapper.find("[data-testid=worker-paused]").exists()).toBe(false);
  });
});

describe("problemText", () => {
  it("backend message is primary; the frontend only prefixes row and column", () => {
    expect(problemText(7, "數量", "數量「abc」不是數字")).toBe("第 7 列（數量）：數量「abc」不是數字");
    expect(problemText(5, null, "這個商品已停售")).toBe("第 5 列：這個商品已停售");
  });

  it("missing message falls back to one generic sentence, never a code", () => {
    expect(problemText(5, null)).toBe(`第 5 列：${GENERIC_PROBLEM}`);
    expect(problemText(5, null, "  ")).toBe(`第 5 列：${GENERIC_PROBLEM}`);
    expect(GENERIC_PROBLEM).not.toMatch(/[a-z]+_[a-z_]+/);
  });
});

describe("import wizard fallbacks", () => {
  it("unknown code row shows the backend message", async () => {
    stubApi(retailBase({ "/api/v1/imports/batches/b1": batchOut({ summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 2, level: "error", code: "brand_new_code", params: {}, message: "這一列的門市不在名單內", skipped: false }] }) }));
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    expect(wrapper.get("[data-testid=import-problem-2]").text()).toContain("這一列的門市不在名單內");
    expect(wrapper.text()).not.toContain("brand_new_code");
  });

  it("enum value the backend already mapped is not shown as unset", async () => {
    stubApi(retailBase({ "/api/v1/imports/batches/b1": batchOut({ status: "needs_mapping", mapping: { payment: 4 }, enum_values: { payment: { 現金: "cash" } }, preview: [["2026/11/04", "1", "1", "1", " 現金 "], ["2026/11/04", "1", "1", "1", "信用卡"]] }) }));
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    expect((wrapper.get("[data-testid=enum-payment-現金]").element as HTMLSelectElement).value).toBe("cash");
    expect((wrapper.get("[data-testid=enum-payment-信用卡]").element as HTMLSelectElement).value).toBe("");
  });

  it("problems download goes through fetch with the company header", async () => {
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": batchOut({ summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 2, level: "error", code: "item_not_found", params: { key: "x" }, skipped: false }] }),
        "/api/v1/imports/batches/b1/problems": () => new Response("a,b", { status: 200, headers: { "Content-Type": "text/csv" } }),
      }),
    );
    vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    const { wrapper } = await mountApp(PAGE);
    await uploadFile(wrapper, "b1");
    await settle();
    expect(wrapper.find("a[download]").exists()).toBe(false);
    await wrapper.get("[data-testid=import-problems-download]").trigger("click");
    await settle();
    const call = fetchMock.mock.calls.find((c) => c[0] === "/api/v1/imports/batches/b1/problems");
    expect(call).toBeTruthy();
    expect(new Headers((call![1] as RequestInit).headers).get("X-Company-Id")).toBeTruthy();
  });
});

/* ── 「從舊系統搬資料」用的匯入精靈選項（SP6 Task 7） ─────────────────────────── */

const ITEM_FIELDS = [
  { key: "code", label: "商品編號", required: true, type: "text", options: null },
  { key: "name", label: "商品名稱", required: true, type: "text", options: null },
  { key: "barcode", label: "條碼", required: false, type: "text", options: null },
];
function migBatch(kind: string, over: Record<string, unknown> = {}) {
  return batchOut({
    kind,
    fields: ITEM_FIELDS,
    file_name: "items.csv",
    headers: ["編號", "名稱", "條碼"],
    preview: [["A001", "紅茶", "4710000000000"]],
    mapping: { code: 0, name: 1, barcode: 2 },
    params: {},
    allow_partial: true,
    commit_error: null,
    ...over,
  });
}
const info = (params_editable: boolean) => ({ kind: "x", label: "x", extensions: [".csv", ".xlsx", ".xls"], formats_label: "CSV 或 Excel", params_editable });

async function openUpload(kind: string, routes: Record<string, unknown>) {
  const fetchMock = stubApi(migBase({ "/api/v1/migration/status": migStatus({ row_version: 2 }), ...routes }));
  const { wrapper } = await mountApp(MIG_PAGE);
  await wrapper.get(`[data-testid=mig-step-${kind.replace(".", "\\.")}]`).trigger("click");
  await settle();
  await wrapper.get(`[data-testid=mig-upload-${kind.replace(".", "\\.")}]`).trigger("click");
  await settle();
  return { wrapper, fetchMock };
}

describe("import wizard for migration", () => {
  it("existing policy radio sends params", async () => {
    const { wrapper, fetchMock } = await openUpload("migration.item", {
      "/api/v1/imports/migration.item/info": info(true),
      "/api/v1/imports/batches/b1": () => json(200, migBatch("migration.item", { params: { existing_policy: "skip" } })),
      "POST /api/v1/imports/batches/b1/params": { result: "b1" },
    });
    // 選檔前就看得到選項與範本
    expect(wrapper.get("[data-testid=import-template]").text()).toBe("下載範本");
    expect((wrapper.get("[data-testid=import-policy-skip]").element as HTMLInputElement).checked).toBe(true);
    const xhr = await uploadFile(wrapper, "b1", "items.csv");
    expect(xhr.url).toBe("/api/v1/imports/migration.item/upload");
    expect((JSON.parse(xhr.body ?? "{}") as { params: unknown }).params).toEqual({ existing_policy: "skip" });
    await settle();
    expect(wrapper.get("[data-testid=import-confirm-hint]").text()).toBe("匯入期間（約 1 分鐘），其他同仁的存檔會稍等。");
    await wrapper.get("[data-testid=import-policy-update]").setValue(true);
    await settle();
    const calls = callsTo(fetchMock, "/api/v1/imports/batches/b1/params");
    expect(calls).toHaveLength(1);
    expect(bodyOf(calls[0])).toEqual({ params: { existing_policy: "update" } });
  });

  it("update policy counts existing rows as importable", async () => {
    // 檔案每一列都已存在：選「用檔案內容更新」時可以確認，說明改成會更新（不是略過）
    let policy = "skip";
    const { wrapper } = await openUpload("migration.item", {
      "/api/v1/imports/migration.item/info": info(true),
      "/api/v1/imports/batches/b1": () => json(200, migBatch("migration.item", { params: { existing_policy: policy }, summary: { ok: 0, warning: 0, error: 0, existing: 3 } })),
      "POST /api/v1/imports/batches/b1/params": () => {
        policy = "update";
        return json(200, { result: "b1" });
      },
    });
    await uploadFile(wrapper, "b1", "items.csv");
    await settle();
    expect(wrapper.get("[data-testid=import-existing]").text()).toContain("這次會自動略過");
    expect((wrapper.get("[data-testid=import-confirm]").element as HTMLButtonElement).disabled).toBe(true);
    await wrapper.get("[data-testid=import-policy-update]").setValue(true);
    await settle();
    expect(wrapper.get("[data-testid=import-summary]").text()).toBe("可以匯入 3 列、有問題 0 列");
    expect(wrapper.get("[data-testid=import-existing]").text()).toContain("這次會用檔案內容更新");
    expect((wrapper.get("[data-testid=import-confirm]").element as HTMLButtonElement).disabled).toBe(false);
  });

  it("policy is hidden when the kind cannot update existing data", async () => {
    const { wrapper } = await openUpload("migration.opening_stock", { "/api/v1/imports/migration.opening_stock/info": info(false) });
    expect(wrapper.find("[data-testid=import-policy]").exists()).toBe(false);
    const xhr = await uploadFile(wrapper, "b1", "stock.csv");
    expect((JSON.parse(xhr.body ?? "{}") as { params: unknown }).params).toEqual({});
  });

  it("committing polls until failed and shows row", async () => {
    let confirmed = false;
    let gets = 0;
    const { wrapper, fetchMock } = await openUpload("migration.opening_stock", {
      "/api/v1/imports/migration.opening_stock/info": info(false),
      "/api/v1/imports/batches/b1": () => {
        if (!confirmed) return json(200, migBatch("migration.opening_stock"));
        gets += 1;
        return json(200, gets === 1 ? migBatch("migration.opening_stock", { status: "committing" }) : migBatch("migration.opening_stock", { status: "failed", commit_error: { code: "import_row_failed", message: "商品 A001 已經停用，不能記期初庫存", row_no: 900, params: {} } }));
      },
      "POST /api/v1/imports/batches/b1/confirm": () => {
        confirmed = true;
        return json(200, { result: "b1" });
      },
      "POST /api/v1/imports/batches/b1/recheck": { result: "b1" },
    });
    await uploadFile(wrapper, "b1", "stock.csv");
    await settle();
    await wrapper.get("[data-testid=import-confirm]").trigger("click");
    await settle();
    expect(wrapper.get("[data-testid=import-committing]").text()).toContain("匯入中，其他同仁的存檔會稍等");
    // 同一句只報讀一次：外層不另設 aria-live，只有一個 status
    expect(wrapper.get("[data-testid=import-committing]").attributes("aria-live")).toBeUndefined();
    expect(wrapper.get("[data-testid=import-committing]").findAll("[role=status]")).toHaveLength(1);
    // 每 2 秒讀一次，直到寫入失敗
    await waitFor(() => wrapper.find("[data-testid=import-failed]").exists(), 5000);
    expect(gets).toBe(2);
    expect(wrapper.get("[data-testid=import-failed-message]").text()).toBe("第 900 列：商品 A001 已經停用，不能記期初庫存");
    await wrapper.get("[data-testid=import-recheck]").trigger("click");
    await settle();
    expect(callsTo(fetchMock, "/api/v1/imports/batches/b1/recheck")).toHaveLength(1);
  }, 10000);

  it("partial import hidden when not allowed", async () => {
    const row = { row_no: 2, level: "error", code: "item_not_found", params: {}, message: "找不到商品 A009", skipped: false };
    const { wrapper } = await openUpload("migration.opening_stock", {
      "/api/v1/imports/migration.opening_stock/info": info(false),
      "/api/v1/imports/batches/b1": migBatch("migration.opening_stock", { allow_partial: false, summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [row] }),
    });
    await uploadFile(wrapper, "b1", "stock.csv");
    await settle();
    expect(wrapper.get("[data-testid=import-problem-2]").text()).toContain("找不到商品 A009");
    expect(wrapper.find("[data-testid=import-skip-2]").exists()).toBe(false);
    expect(wrapper.find("[data-testid=import-skip-all]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=import-no-partial]").text()).toContain("不能只匯入沒有問題的列");
  });

  it("partial import offered when allowed", async () => {
    const row = { row_no: 2, level: "error", code: "item_not_found", params: {}, message: "找不到商品 A009", skipped: false };
    const { wrapper } = await openUpload("migration.item", {
      "/api/v1/imports/migration.item/info": info(true),
      "/api/v1/imports/batches/b1": migBatch("migration.item", { summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [row] }),
    });
    await uploadFile(wrapper, "b1", "items.csv");
    await settle();
    expect(wrapper.find("[data-testid=import-skip-2]").exists()).toBe(true);
    expect(wrapper.get("[data-testid=import-skip-all]").text()).toContain("只匯入沒有問題的列");
  });

  // 裁定 R-15：沒有 `messages` prop，也沒有前端範本；後端的 message 照登，前端只加列號
  it("backend message is shown with the row prefix", async () => {
    const MSG = "條碼 4710000000000 和第 2 列重複。一個條碼只能對應一項商品，請刪掉其中一列，或把其中一列的條碼清空";
    const { wrapper } = await openUpload("migration.item", {
      "/api/v1/imports/migration.item/info": info(true),
      "/api/v1/imports/batches/b1": migBatch("migration.item", { mapping: { code: 0, name: 1 }, summary: { ok: 1, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 3, level: "error", code: "barcode_duplicate_in_file", params: { value: "4710000000000", other_row: 2 }, message: MSG, skipped: false }] }),
    });
    await uploadFile(wrapper, "b1", "items.csv");
    await settle();
    expect(wrapper.get("[data-testid=import-problem-3]").text()).toContain(`第 3 列：${MSG}`);
    expect(wrapper.text()).not.toContain("barcode_duplicate_in_file");
  });

  it("resume opens a failed batch from the step list", async () => {
    stubApi(
      migBase({
        "/api/v1/migration/status": migStatus({ row_version: 2 }, { "migration.opening_stock": { batches: [{ id: "b1", status: "failed", rows: 3, committed_at: null, voided: false }] } }),
        "/api/v1/imports/migration.opening_stock/info": info(false),
        "/api/v1/imports/batches/b1": migBatch("migration.opening_stock", { status: "failed", commit_error: { code: "import_commit_aborted", message: "背景寫入中斷了", row_no: null } }),
      }),
    );
    const { wrapper } = await mountApp(MIG_PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.opening_stock]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=mig-batch-open-b1]").trigger("click");
    await settle();
    expect(wrapper.find("[data-testid=import-pick]").exists()).toBe(false);
    expect(wrapper.get("[data-testid=import-failed-message]").text()).toBe("背景寫入中斷了");
  });
});

describe("import wizard background polling", () => {
  const before = importPoll.intervalMs;
  beforeEach(() => {
    importPoll.intervalMs = 30;
  });
  afterEach(() => {
    importPoll.intervalMs = before;
  });

  /** 打開一個寫入中的批次（從步驟的批次清單），批次的回應由 `batch` 決定。 */
  async function resumeCommitting(batch: () => Response) {
    let statusGets = 0;
    const fetchMock = stubApi(
      migBase({
        "/api/v1/migration/status": () => {
          statusGets += 1;
          return json(200, migStatus({ row_version: 2 }, { "migration.opening_stock": { batches: [{ id: "b1", status: "committing", rows: 3, committed_at: null, voided: false }] } }));
        },
        "/api/v1/imports/migration.opening_stock/info": info(false),
        "/api/v1/imports/batches/b1": batch,
      }),
    );
    const { wrapper } = await mountApp(MIG_PAGE);
    await wrapper.get("[data-testid=mig-step-migration\\.opening_stock]").trigger("click");
    await settle();
    await wrapper.get("[data-testid=mig-batch-open-b1]").trigger("click");
    await settle();
    const gets = () => fetchMock.mock.calls.filter((c) => c[0] === "/api/v1/imports/batches/b1").length;
    return { wrapper, gets, statusGets: () => statusGets };
  }
  const pause = (ms: number) => new Promise((r) => setTimeout(r, ms));

  it("success emits done and the step list reloads", async () => {
    let n = 0;
    const { wrapper, statusGets } = await resumeCommitting(() => {
      n += 1;
      return json(200, migBatch("migration.opening_stock", { status: n < 3 ? "committing" : "committed" }));
    });
    const before = statusGets();
    await waitFor(() => wrapper.find("[data-testid=import-done]").exists());
    expect(wrapper.find("[data-testid=import-done]").exists()).toBe(true);
    await waitFor(() => statusGets() > before);
    expect(statusGets()).toBeGreaterThan(before);
  });

  it("unmount stops polling", async () => {
    const { wrapper, gets } = await resumeCommitting(() => json(200, migBatch("migration.opening_stock", { status: "committing" })));
    await wrapper.get("[data-testid=mig-wizard-close]").trigger("click");
    await settle();
    const count = gets();
    await pause(150);
    await settle();
    expect(gets()).toBe(count);
  });

  it("a 4xx stops polling and keeps the message", async () => {
    let n = 0;
    const { wrapper, gets } = await resumeCommitting(() => {
      n += 1;
      return n === 1 ? json(200, migBatch("migration.opening_stock", { status: "committing" })) : json(404, { error: { code: "import_batch_missing", message: "找不到這批資料（後端）" } });
    });
    await waitFor(() => wrapper.find("[data-testid=import-error]").exists());
    expect(wrapper.get("[data-testid=import-error]").text()).toBe("找不到這批資料（後端）");
    const count = gets();
    await pause(150);
    await settle();
    expect(gets()).toBe(count);
  });

  it("a transient error is cleared once polling recovers", async () => {
    let n = 0;
    const { wrapper } = await resumeCommitting(() => {
      n += 1;
      if (n === 2) return json(503, { error: { code: "unavailable", message: "暫時讀不到（後端）" } });
      return json(200, migBatch("migration.opening_stock", { status: n < 4 ? "committing" : "committed" }));
    });
    await waitFor(() => wrapper.find("[data-testid=import-done]").exists());
    expect(n).toBeGreaterThanOrEqual(4);
    expect(wrapper.find("[data-testid=import-error]").exists()).toBe(false);
  });
});
