import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, resetClient, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { batchOut, health, installXhr, json, retailBase, uploadFile } from "./erpRetailHarness";
import { KNOWN_PROBLEM_CODES, problemText } from "../src/modules/shared/production/importProblems";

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
        "/api/v1/imports/batches/b1": () => json(200, mapped ? batchOut({ summary: { ok: 2, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 4, level: "error", code: "number_invalid", params: { field_label: "數量", value: "兩個" }, skipped: false }] }) : batchOut({ status: "needs_mapping", mapping: {}, unmapped_required: ["date", "item_key", "qty", "amount"] })),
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
    expect(wrapper.get("[data-testid=import-problem-4]").text()).toContain("第 4 列的「數量」應該是數字，看到的是「兩個」");
    expect((wrapper.get("[data-testid=import-confirm]").element as HTMLButtonElement).disabled).toBe(true);
  });

  it("missing barcode create item then recheck", async () => {
    let rechecked = false;
    const fetchMock = stubApi(
      retailBase({
        "/api/v1/imports/batches/b1": () =>
          json(200, rechecked ? batchOut({ summary: { ok: 3, warning: 0, error: 0, existing: 0 } }) : batchOut({ summary: { ok: 2, warning: 0, error: 1, existing: 0 }, rows: [{ row_no: 3, level: "error", code: "item_not_found", params: { key: "4710000000000" }, skipped: false }] })),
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
    expect(wrapper.get("[data-testid=import-problem-3]").text()).toContain("第 3 列的條碼 4710000000000 找不到商品");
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
  it("every known code gives a plain sentence without the raw code", () => {
    for (const code of KNOWN_PROBLEM_CODES) {
      const t = problemText(code, { field_label: "數量", value: "abc", key: "abc", invoice_no: "AB-1", item: "紅茶", warehouse: "中山店", after: "-2" }, 7, "欄名");
      expect(t).toContain("第 7 列");
      expect(t).not.toContain(code);
      expect(t).not.toMatch(/[a-z]+_[a-z_]+/);
    }
  });

  it("unknown code uses the backend message, else a generic sentence, never the code", () => {
    const withMessage = problemText("brand_new_code", {}, 5, null, "這個商品已停售");
    expect(withMessage).toBe("第 5 列：這個商品已停售");
    const generic = problemText("brand_new_code", {}, 5, null);
    expect(generic).toContain("第 5 列");
    expect(generic).not.toContain("brand_new_code");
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
