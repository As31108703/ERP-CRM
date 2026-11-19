import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { ACC_MODULES, C1, roleView } from "./prodHarness";
import "../src/modules/accounting/production/PayoutsPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/settlement-inbox/imports";
const PAYOUTS = "/api/v1/accounting/payouts";
type Obj = Record<string, unknown>;

/** 啟用撥款報表進件的公司（`settlement_inbox` 依賴會計與通路）。 */
const MODULES = [...ACC_MODULES, "channels", "settlement_inbox"];
const receipt = (result: string, over: Obj = {}) => ({ result, replayed: false, version: 5, csrf: "csrf-view", receipt: { version: 5 }, ...over });

const PAYOUT_HEAD = {
  id: "p1",
  channel_account_id: "ch1",
  channel_name: "蝦皮好客店",
  kind: "payout",
  kind_label: "撥款（後端）",
  statement_key: "SP-20261115-01",
  period_from: "2026-11-01",
  period_to: "2026-11-14",
  payout_date: "2026-11-15",
  net_amount: 42408,
  status: "unconfirmed",
  status_label: "還沒入帳（後端）",
};

function statement(key: string, over: Obj = {}): Obj {
  return {
    statement_key: key,
    key_from_file: false,
    key_note: null,
    kind: "payout",
    kind_label: "撥款（後端）",
    payout_date: "2026-11-15",
    period_from: "2026-11-01",
    period_to: "2026-11-14",
    lines: 12,
    net_amount: 42408,
    mismatched_lines: [],
    status: "new",
    status_label: "新的撥款（後端）",
    problem: null,
    warnings: [],
    ...over,
  };
}

function summary(over: Obj = {}): Obj {
  return {
    batch_id: "s1",
    import_kind: "payout_shopee_income",
    status: "checked",
    label: "蝦皮進帳報表（後端）",
    channel_account: { id: "ch1", display_name: "蝦皮好客店" },
    headline: "這是蝦皮進帳報表：撥款 2 次，共 30 筆訂單（後端）",
    details_purged: false,
    statements: [
      statement("SP-20261115-01", { mismatched_lines: [3, 7] }),
      statement("file:abc:2026-11-29", {
        key_from_file: true,
        key_note: "這份報表沒有撥款編號，系統用檔案內容與撥款日辨認，同一份檔案重傳不會重複（後端）",
        payout_date: "2026-11-29",
        status: null,
        status_label: null,
        warnings: [{ code: "possible_duplicate", label: "這個撥款日已經從另一份檔案匯入過撥款資料，請確認不是同一次撥款（後端）" }],
      }),
    ],
    other_fee_columns: ["活動費"],
    notices: ["「活動費」已先歸到『其他費用』（後端）"],
    unparsable_rows: 0,
    previous_upload: null,
    results: [],
    ...over,
  };
}

function base(over: Obj = {}, perms: string[] | null = null, modules = MODULES): Obj {
  const view = roleView("owner", C1, "csrf-view", modules);
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": { ...view, permissions: perms ?? view.permissions, nav_features: ["channel_accounts"] },
    "/api/v1/erp/options": { payout_statuses: [] },
    "/api/v1/sales/channel-accounts": [],
    [PAYOUTS]: { items: [PAYOUT_HEAD] },
    ...over,
  };
}

const q = <T extends Element = HTMLElement>(sel: string) => document.querySelector(sel) as T | null;
async function click(sel: string): Promise<void> {
  const el = q(sel);
  if (!el) throw new Error(`找不到 ${sel}`);
  el.click();
  await settle();
}
/** 一直等到條件成立（每次先 settle 再檢查），不靠固定的輪數。 */
async function settleUntil(check: () => void): Promise<void> {
  await vi.waitFor(
    async () => {
      await settle();
      check();
    },
    { timeout: 3000, interval: 5 },
  );
}
async function pick(file: File, how: "pick" | "drop" = "drop"): Promise<void> {
  if (how === "drop") {
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(drop, "dataTransfer", { value: { files: [file] } });
    q("[data-testid=payout-upload-drop]")!.dispatchEvent(drop);
  } else {
    const input = q<HTMLInputElement>("[data-testid=payout-upload-input]")!;
    Object.defineProperty(input, "files", { value: [file], configurable: true });
    input.dispatchEvent(new Event("change"));
  }
  // FileReader 是非同步的：等到送出並有結果
  await settleUntil(() => expect(document.body.textContent).not.toContain("辨識中…"));
}

describe("payout upload", () => {
  it("preview statements then confirm", async () => {
    let committed = false;
    const fetchMock = stubApi(
      base({
        [`POST ${API}`]: receipt("s1", { batch_id: "s1", import_kind: "payout_shopee_income", label: "蝦皮進帳報表（後端）", channel_account_id: "ch1" }),
        [`${API}/s1/summary`]: () =>
          json(
            200,
            committed
              ? summary({ status: "committed", statements: [], other_fee_columns: [], notices: [], results: [{ statement_key: "SP-20261115-01", kind: "payout", kind_label: "撥款（後端）", status: "created", status_label: "已匯入（後端）", statement_id: "p2", mismatched_lines: [3, 7] }] })
              : summary(),
          ),
        "POST /api/v1/imports/batches/s1/confirm": () => {
          committed = true;
          return json(200, receipt("s1"));
        },
      }),
    );
    await mountApp("/erp/accounting/payouts");
    expect(q("[data-testid=payout-upload]")).not.toBeNull();
    await pick(new File(["撥款"], "income.xlsx"));
    const [post] = callsTo(fetchMock, API);
    expect(bodyOf(post)).toMatchObject({ file_name: "income.xlsx" });
    expect(typeof bodyOf(post).content_base64).toBe("string");
    expect(bodyOf(post).channel_account_id).toBeUndefined();

    expect(q("[data-testid=payout-preview-headline]")?.textContent).toBe("這是蝦皮進帳報表：撥款 2 次，共 30 筆訂單（後端）");
    const first = q("[data-testid=payout-statement-SP-20261115-01]")!;
    expect(first.textContent).toContain("撥款日 2026-11-15");
    expect(first.textContent).toContain("期間 2026-11-01 ～ 2026-11-14");
    expect(first.textContent).toContain("12 筆");
    expect(first.textContent).toContain("42,408");
    expect(first.querySelector("[data-testid=payout-statement-status]")?.textContent).toBe("新的撥款（後端）");
    expect(first.querySelector("[data-testid=payout-statement-mismatch]")?.textContent).toContain("第 3 列、第 7 列");
    const second = q(`[data-testid="payout-statement-file:abc:2026-11-29"]`)!;
    expect(second.querySelector("[data-testid=payout-statement-status]")?.textContent).toBe("確認後顯示");
    expect(second.querySelector("[data-testid=payout-statement-warning-possible_duplicate]")?.textContent).toContain("請確認不是同一次撥款（後端）");
    expect(second.querySelector("[data-testid=payout-statement-key-note]")?.textContent).toContain("這份報表沒有撥款編號");
    expect(q("[data-testid=payout-preview-other-fees]")?.textContent).toContain("「活動費」");
    expect(q("[data-testid=payout-preview-notices]")?.textContent).toContain("「活動費」已先歸到『其他費用』（後端）");
    expect(q("[data-testid=payout-preview-basis]")?.textContent).toContain("以這裡最新的摘要為準");

    const before = callsTo(fetchMock, PAYOUTS, "GET").length;
    await click("[data-testid=payout-confirm]");
    expect(callsTo(fetchMock, "/api/v1/imports/batches/s1/confirm")).toHaveLength(1);
    await settleUntil(() => expect(q("[data-testid=payout-preview-done]")).not.toBeNull());
    expect(q("[data-testid=payout-result-SP-20261115-01]")?.textContent).toContain("已匯入（後端）");
    expect(q("[data-testid=payout-confirm]")).toBeNull();
    // 確認後重新讀撥款清單
    expect(callsTo(fetchMock, PAYOUTS, "GET").length).toBe(before + 1);
  });

  it("problem rows statement too large and rejected statement", async () => {
    const fetchMock = stubApi(
      base({
        [`POST ${API}`]: receipt("s1", { batch_id: "s1" }),
        [`${API}/s1/summary`]: summary({
          unparsable_rows: 1,
          statements: [statement("SP-LONG", { status: null, status_label: null, problem: { code: "statement_key_too_long", message: "撥款編號太長（後端）" } })],
          other_fee_columns: [],
          notices: [],
        }),
        "/api/v1/imports/batches/s1": {
          rows: [
            { row_no: 2, level: "ok", skipped: false, message: null },
            { row_no: 5, level: "error", skipped: false, message: "第 5 列所屬的撥款有 6000 筆，超過一份撥款資料最多 5000 筆的上限（後端）" },
          ],
        },
        "POST /api/v1/imports/batches/s1/skip": receipt("s1"),
      }),
    );
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "big.xlsx"), "pick");
    expect(q("[data-testid=payout-statement-SP-LONG] [data-testid=payout-statement-status]")?.textContent).toBe("撥款編號太長（後端）");
    expect(q("[data-testid=payout-problem-5]")?.textContent).toContain("第 5 列：第 5 列所屬的撥款有 6000 筆");
    expect(q("[data-testid=payout-problem-2]")).toBeNull();
    await click("[data-testid=payout-skip-5]");
    expect(bodyOf(callsTo(fetchMock, "/api/v1/imports/batches/s1/skip")[0])).toEqual({ rows: [5], skip: true });
  });

  it("purged details show the confirmed results", async () => {
    stubApi(
      base({
        [`POST ${API}`]: receipt("s1", { batch_id: "s1" }),
        [`${API}/s1/summary`]: summary({
          status: "committed",
          details_purged: true,
          details_purged_note: "這份檔案的明細已經清除（確認超過 7 天），以下是確認時的結果。（後端）",
          headline: "已匯入：撥款 1 次（後端）",
          statements: [],
          other_fee_columns: [],
          notices: [],
          results: [{ statement_key: "SP-1", kind: "payout", kind_label: "撥款（後端）", status: "unchanged", status_label: "沒有變動（後端）", statement_id: "p1", mismatched_lines: [] }],
        }),
      }),
    );
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "old.xlsx"));
    // 天數是後端的句子（保存期限改了也跟著變）
    expect(q("[data-testid=payout-preview-purged]")?.textContent).toBe("這份檔案的明細已經清除（確認超過 7 天），以下是確認時的結果。（後端）");
    expect(q("[data-testid=payout-result-SP-1]")?.textContent).toContain("沒有變動（後端）");
    expect(q("[data-testid=payout-confirm]")).toBeNull();
  });

  it("only with recon write and orders file redirect", async () => {
    // 沒有 recon:write：進不了撥款頁，也就沒有上傳區
    const noRecon = roleView("sales", C1, "csrf-view", MODULES).permissions.filter((p: string) => p !== "recon:write");
    stubApi(base({}, noRecon));
    await mountApp("/erp/accounting/payouts");
    expect(q("[data-testid=payout-upload]")).toBeNull();
    document.body.innerHTML = "";

    // 有 recon:write 但公司沒有啟用撥款報表進件：撥款頁照常，沒有上傳區
    resetClient();
    stubApi(base({}, null, ACC_MODULES));
    await mountApp("/erp/accounting/payouts");
    expect(q("[data-testid=page-payouts]")).not.toBeNull();
    expect(q("[data-testid=payout-upload]")).toBeNull();
    document.body.innerHTML = "";

    // 訂單報表：照登後端訊息並連到通路頁
    resetClient();
    stubApi(base({ [`POST ${API}`]: err(409, "file_is_orders", "這是訂單報表，請到『通路』頁上傳（後端）") }));
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "orders.xlsx"));
    expect(q("[data-testid=payout-upload-orders]")?.textContent).toBe("這是訂單報表，請到『通路』頁上傳（後端）");
    expect(q("[data-testid=payout-upload-channels-link]")?.getAttribute("href")).toContain("/erp/channels");
  });

  it("no matching shop guides to the channels page", async () => {
    const accountRequired = () => json(409, { error: { code: "channel_account_required", message: "這份報表是哪個賣場的？請選擇（後端）", detail: { accounts: [] } } });
    const view = roleView("owner", C1, "csrf-view", MODULES);
    stubApi(base({ [`POST ${API}`]: accountRequired }, [...view.permissions, "channels:manage", "sales:write"]));
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "h101.xlsx"));
    await settleUntil(() => expect(q("[data-testid=payout-upload-ask-account]")).not.toBeNull());
    expect(q("[data-testid=payout-upload-no-account]")?.textContent).toContain("請先到通路頁新增這個平台的賣場");
    expect(q("[data-testid=payout-upload-to-channels]")?.getAttribute("href")).toContain("/erp/channels");
    document.body.innerHTML = "";

    // 不能新增通路的角色：只有說明，沒有連結
    resetClient();
    stubApi(base({ [`POST ${API}`]: accountRequired }, view.permissions.filter((p: string) => p !== "channels:manage")));
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "h101.xlsx"));
    await settleUntil(() => expect(q("[data-testid=payout-upload-no-account]")).not.toBeNull());
    expect(q("[data-testid=payout-upload-to-channels]")).toBeNull();
  });

  it("ambiguous file and account choice retry with the choice", async () => {
    const fetchMock = stubApi(
      base({
        [`POST ${API}`]: (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as Obj;
          if (!body.import_kind) {
            return json(409, { error: { code: "file_kind_ambiguous", message: "這份檔案有不只一個平台的報表格式都符合，請選擇是哪一種（後端）", detail: { candidates: [{ import_kind: "payout_momo_store_h101", adapter_kind: "momo_store", kind: "settlement", label: "mo店+ H101（後端）" }, { import_kind: "payout_pchome_24h", adapter_kind: "pchome_24h", kind: "settlement", label: "PChome 對帳單（後端）" }] } } });
          }
          if (!body.channel_account_id) {
            return json(409, { error: { code: "channel_account_required", message: "這份報表是哪個賣場的？請選擇（後端）", detail: { accounts: [{ id: "ch1", display_name: "momo 一店" }, { id: "ch2", display_name: "momo 二店" }] } } });
          }
          return json(200, receipt("s1", { batch_id: "s1" }));
        },
        [`${API}/s1/summary`]: summary(),
      }),
    );
    await mountApp("/erp/accounting/payouts");
    await pick(new File(["x"], "h101.xlsx"));
    expect(q("[data-testid=payout-upload-ask-kind]")?.textContent).toContain("請選擇是哪一種（後端）");
    await click("[data-testid=payout-upload-kind-payout_momo_store_h101]");
    await settleUntil(() => expect(q("[data-testid=payout-upload-ask-account]")).not.toBeNull());
    await click("[data-testid=payout-upload-account-ch2]");
    await settleUntil(() => expect(q("[data-testid=payout-preview-headline]")).not.toBeNull());
    const posts = callsTo(fetchMock, API);
    expect(posts).toHaveLength(3);
    expect(bodyOf(posts[2])).toMatchObject({ file_name: "h101.xlsx", import_kind: "payout_momo_store_h101", channel_account_id: "ch2" });
    expect(bodyOf(posts[2]).content_base64).toBe(bodyOf(posts[0]).content_base64);
  });
});
