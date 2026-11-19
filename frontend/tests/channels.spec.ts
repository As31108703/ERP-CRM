import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";
import "../src/modules/channels/production/ChannelsPage.vue";
import "../src/modules/channels/production/ChannelOrderPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/channels";
type Obj = Record<string, unknown>;

/** 啟用通路模組的公司（SP5 Task 3：`channels:read` 所有角色、`channels:write` 老闆／業務／倉管、`channels:manage` 老闆）。 */
const CHN_MODULES = ["crm", "inventory", "purchasing", "sales", "channels"];
function chnView(extra: string[] = ["channels:read", "channels:write", "channels:manage"], role: Parameters<typeof roleView>[0] = "owner") {
  const view = roleView(role, C1, "csrf-view", CHN_MODULES);
  return { ...view, permissions: [...view.permissions, ...extra] };
}

const receipt = (result: string, over: Obj = {}) => ({ result, replayed: false, version: 5, csrf: "csrf-view", receipt: { version: 5 }, ...over });

function account(over: Obj = {}): Obj {
  return {
    channel_account_id: "ca1",
    kind: "shopee",
    kind_label: "蝦皮（後端）",
    platform_name: "蝦皮",
    display_name: "蝦皮主店",
    external_shop_id: "S1",
    connection: "file",
    connection_label: "上傳報表（後端）",
    status: "active",
    capabilities: ["file_orders", "file_settlement"],
    file_kinds: [{ kind: "orders", label: "蝦皮訂單報表" }],
    credential: null,
    last_synced_at: null,
    last_import_at: "2026-11-18T09:30:00+08:00",
    attention_count: 3,
    row_version: 2,
    ...over,
  };
}

const TEXT = { problem: "蝦皮商品『藍色杯子』的貨號「B-01」在本系統找不到商品。（後端）", reason: "系統用貨號對商品（後端）", fix: "請到蝦皮後台把貨號填成本系統的商品編號（後端）" };

function order(over: Obj = {}): Obj {
  return {
    id: "o1",
    channel_account_id: "ca1",
    account_label: "蝦皮主店",
    external_order_id: "2611180001",
    status: "awaiting_shipment",
    status_label: "待出貨（後端）",
    placed_at: "2026-11-18T09:00:00+08:00",
    order_total: 1050,
    attention: "sku_unknown",
    attention_text: TEXT,
    sales_order: null,
    updated_at: "2026-11-18T09:05:00+08:00",
    row_version: 3,
    attention_actions: [
      { code: "rematch", label: "重新比對（後端）" },
      { code: "resolve", label: "標記已處理（後端）" },
    ],
    ...over,
  };
}

function summary(over: Obj = {}): Obj {
  return {
    batch_id: "b1",
    import_kind: "channel_orders_shopee",
    status: "checked",
    label: "蝦皮訂單報表",
    channel_account: { id: "ca1", display_name: "蝦皮主店" },
    headline: "這是蝦皮訂單報表，共 120 筆：新訂單 100 筆、已存在 20 筆（其中 5 筆狀態有更新）（後端）",
    sentence: "會新增 100 筆訂單，2 筆需要你處理（後端）",
    orders: { total: 120, new: 100, existing: 20, status_update: 5, older_skipped: 0, attention: 2, skipped: 0 },
    unparsable_rows: 1,
    attention_items: [
      { row_no: 4, external_order_id: "2611180004", level: "warning", code: "sku_unknown", text: TEXT },
      { row_no: 9, external_order_id: null, level: "error", code: "order_invalid", text: { problem: "第 9 列的數量不是數字（後端）", reason: "看不懂（後端）", fix: "修正檔案後重新上傳（後端）" } },
    ],
    previous_upload: null,
    progress: null,
    ...over,
  };
}

function base(over: Obj = {}, health: Obj = PROD_HEALTH): Obj {
  return {
    "/api/health": health,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": chnView(),
    [`${API}/accounts`]: { items: [account(), account({ channel_account_id: "ca2", display_name: "蝦皮二店", connection: "api", connection_label: "API 自動抓單（後端）", attention_count: 0, last_import_at: null, last_synced_at: "2026-11-18T10:00:00+08:00", credential: { configured: true, last4: "9912" } })] },
    [`${API}/attention/count`]: { total: 3, by_account: { ca1: 3 } },
    [`${API}/orders?limit=50`]: { items: [order()], next_cursor: null },
    [`${API}/orders?limit=50&attention=any`]: { items: [order()], next_cursor: null },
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
const typeInto = (el: Element | null, value: string) => {
  const input = el as HTMLInputElement;
  input.value = value;
  input.dispatchEvent(new Event("input"));
};

async function pickFiles(files: File[], how: "pick" | "drop" = "pick"): Promise<void> {
  if (how === "drop") {
    const drop = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(drop, "dataTransfer", { value: { files } });
    q("[data-testid=upload-drop]")!.dispatchEvent(drop);
  } else {
    const input = q<HTMLInputElement>("[data-testid=upload-input]")!;
    Object.defineProperty(input, "files", { value: files, configurable: true });
    input.dispatchEvent(new Event("change"));
  }
  // FileReader 是非同步的：等到每個檔案都送出並有結果（不是固定等幾輪）
  await settleUntil(uploadsIdle);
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
const uploadsIdle = () => expect(document.body.textContent).not.toMatch(/辨識中…|等前一個檔案送完…/);

describe("channels page", () => {
  it("cards show connection and attention count", async () => {
    stubApi(base());
    await mountApp("/erp/channels");
    const card = q("[data-testid=channel-card-ca1]")!;
    expect(card.textContent).toContain("蝦皮（後端）");
    expect(card.textContent).toContain("蝦皮主店");
    expect(card.querySelector("[data-testid=channel-card-connection]")?.textContent).toBe("連線方式：上傳報表（後端）");
    expect(card.querySelector("[data-testid=channel-card-latest]")?.textContent).toContain("2026-11-18 09:30");
    expect(q("[data-testid=channel-card-attention-ca1]")?.textContent?.trim()).toBe("需要處理 3 筆");
    const second = q("[data-testid=channel-card-ca2]")!;
    expect(second.querySelector("[data-testid=channel-card-connection]")?.textContent).toBe("連線方式：API 自動抓單（後端）");
    expect(second.textContent).toContain("已設定（末四碼 9912）");
    expect(q("[data-testid=channel-card-attention-ca2]")).toBeNull();
    // 分頁上的待處理數字照後端的計數；按卡片的「需要處理」切到待處理
    expect(q("[data-testid=channels-tab-attention]")?.textContent).toContain("待處理（3）");
    expect(q("[data-testid=order-o1]")?.textContent).toContain("待出貨（後端）");
    await click("[data-testid=channel-card-attention-ca1]");
    expect(q("[data-testid=attention-list]")).not.toBeNull();
    // 側欄「通路」分組有這一頁
    expect(q("[data-testid=nav-group-channels]")?.textContent).toContain("通路訂單");
  });

  it("drop two files detects each and asks account", async () => {
    const fetchMock = stubApi(
      base({
        [`POST ${API}/imports`]: (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as Obj;
          if (body.file_name === "a.xlsx") return json(200, receipt("b1", { batch_id: "b1", import_kind: "channel_orders_shopee", label: "蝦皮訂單報表", channel_account_id: "ca1" }));
          if (!body.channel_account_id) {
            return json(409, { error: { code: "channel_account_required", message: "這份蝦皮報表是哪個賣場的？請選擇", detail: { kind: "shopee", accounts: [{ id: "ca1", display_name: "蝦皮主店" }, { id: "ca2", display_name: "蝦皮二店" }] } } });
          }
          return json(200, receipt("b2", { batch_id: "b2", import_kind: "channel_orders_shopee", label: "蝦皮訂單報表", channel_account_id: body.channel_account_id }));
        },
        [`${API}/imports/b1/summary`]: summary(),
        [`${API}/imports/b2/summary`]: summary({ batch_id: "b2", channel_account: { id: "ca2", display_name: "蝦皮二店" } }),
      }),
    );
    await mountApp("/erp/channels");
    await pickFiles([new File(["訂單編號,訂單狀態\n1,待出貨"], "a.xlsx"), new File(["訂單編號,訂單狀態\n2,待出貨"], "b.xlsx")], "drop");

    const posts = callsTo(fetchMock, `${API}/imports`, "POST");
    expect(posts).toHaveLength(2);
    expect(bodyOf(posts[0])).toMatchObject({ file_name: "a.xlsx" });
    expect(typeof bodyOf(posts[0]).content_base64).toBe("string");
    expect(bodyOf(posts[1]).channel_account_id).toBeUndefined();
    expect(q("[data-testid=preview-b1]")).not.toBeNull();

    const ask = q("[data-testid=upload-ask-account]")!;
    expect(ask.textContent).toContain("這份蝦皮報表是哪個賣場的？");
    const options = ask.parentElement!.querySelectorAll("[data-testid^=upload-account-]");
    expect(options).toHaveLength(2);
    await click("[data-testid=upload-account-ca2]");
    await settleUntil(() => expect(q("[data-testid=preview-b2]")).not.toBeNull());

    const again = callsTo(fetchMock, `${API}/imports`, "POST");
    expect(again).toHaveLength(3);
    expect(bodyOf(again[2])).toMatchObject({ file_name: "b.xlsx", channel_account_id: "ca2" });
    expect(bodyOf(again[2]).content_base64).toBe(bodyOf(posts[1]).content_base64);
    expect(q("[data-testid=preview-b2]")).not.toBeNull();
  });

  it("ambiguous file retries with the chosen import kind and settlement links to payouts", async () => {
    const fetchMock = stubApi(
      base({
        "/api/v1/workspace/view": chnView(["channels:read", "channels:write", "channels:manage", "recon:write"]),
        [`POST ${API}/imports`]: (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as Obj;
          if (body.file_name === "pay.csv") return err(409, "file_is_settlement", "這是撥款報表，請到『撥款對帳』頁上傳")();
          if (!body.import_kind) {
            return json(409, { error: { code: "file_kind_ambiguous", message: "這份檔案有不只一個平台的報表格式都符合，請選擇是哪一種", detail: { candidates: [{ import_kind: "channel_orders_momo_store", adapter_kind: "momo_store", kind: "orders", label: "mo店+ E106 訂單總覽（後端）" }, { import_kind: "channel_orders_pchome_24h", adapter_kind: "pchome_24h", kind: "orders", label: "PChome 24h 廠商訂單報表（後端）" }] } } });
          }
          return json(200, receipt("b3", { batch_id: "b3" }));
        },
        [`${API}/imports/b3/summary`]: summary({ batch_id: "b3" }),
      }),
    );
    await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "orders.xlsx"), new File(["y"], "pay.csv")]);
    expect(q("[data-testid=upload-ask-kind]")?.textContent).toContain("請選擇是哪一種");
    expect(document.body.textContent).toContain("PChome 24h 廠商訂單報表（後端）");
    expect(q("[data-testid=upload-settlement]")?.textContent).toBe("這是撥款報表，請到『撥款對帳』頁上傳");
    expect(q("[data-testid=upload-payouts-link]")?.getAttribute("href")).toContain("/erp/accounting/payouts");
    await click("[data-testid=upload-kind-channel_orders_pchome_24h]");
    await settleUntil(() => expect(q("[data-testid=preview-b3]")).not.toBeNull());
    const posts = callsTo(fetchMock, `${API}/imports`, "POST");
    expect(bodyOf(posts[posts.length - 1])).toMatchObject({ file_name: "orders.xlsx", import_kind: "channel_orders_pchome_24h" });
    expect(q("[data-testid=preview-b3]")).not.toBeNull();
  });

  it("file over 20 MB is not sent", async () => {
    const fetchMock = stubApi(base());
    await mountApp("/erp/channels");
    const big = new File(["x"], "big.xlsx");
    Object.defineProperty(big, "size", { value: 20 * 1024 * 1024 + 1 });
    await pickFiles([big]);
    expect(q("[data-testid=upload-error]")?.textContent).toContain("最多 20 MB");
    expect(callsTo(fetchMock, `${API}/imports`, "POST")).toHaveLength(0);
  });

  it("preview headline cards and confirm progress", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    let state: "checked" | "writing" | "done" = "checked";
    const fetchMock = stubApi(
      base({
        [`POST ${API}/imports`]: receipt("b1", { batch_id: "b1" }),
        [`${API}/imports/b1/summary`]: () =>
          json(
            200,
            summary({
              status: state === "checked" ? "checked" : "committed",
              progress: state === "checked" ? null : state === "writing" ? { status: "running", total: 120, done: 50, failed: 0 } : { status: "done", total: 120, done: 118, failed: 2 },
            }),
          ),
        "POST /api/v1/imports/batches/b1/skip": receipt("b1"),
        "POST /api/v1/imports/batches/b1/confirm": () => {
          state = "writing";
          return json(200, receipt("b1"));
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "a.xlsx")]);
    expect(q("[data-testid=preview-headline]")?.textContent).toBe("這是蝦皮訂單報表，共 120 筆：新訂單 100 筆、已存在 20 筆（其中 5 筆狀態有更新）（後端）");
    expect(q("[data-testid=preview-new]")?.textContent).toContain("100");
    expect(q("[data-testid=preview-status-update]")?.textContent).toContain("5");
    expect(q("[data-testid=preview-attention]")?.textContent).toContain("2");
    expect(q("[data-testid=preview-sentence]")?.textContent).toBe("會新增 100 筆訂單，2 筆需要你處理（後端）");
    // 明細是後端的三段說明；略過一列送框架的 skip
    expect(q("[data-testid=preview-item-4]")?.textContent).toContain(TEXT.problem);
    // 只有後端標為 error（不能匯入）的列可以略過；warning 的列照樣匯入、進待處理
    expect(q("[data-testid=preview-skip-4]")).toBeNull();
    await click("[data-testid=preview-skip-9]");
    expect(bodyOf(callsTo(fetchMock, "/api/v1/imports/batches/b1/skip")[0])).toEqual({ rows: [9], skip: true });

    await click("[data-testid=preview-confirm]");
    expect(callsTo(fetchMock, "/api/v1/imports/batches/b1/confirm")).toHaveLength(1);
    expect(q("[data-testid=preview-progress]")?.textContent).toBe("已寫入 50／120");
    expect(q("[data-testid=preview-confirm]")).toBeNull();

    state = "done";
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(q("[data-testid=preview-progress]")).toBeNull();
    expect(q("[data-testid=preview-result]")?.textContent).toContain("寫入 118 筆");
    expect(q("[data-testid=preview-result]")?.textContent).toContain("2 筆沒有成功");
    // 寫完後卡片重新讀取，之後不再讀進度
    const reads = callsTo(fetchMock, `${API}/imports/b1/summary`, "GET").length;
    await vi.advanceTimersByTimeAsync(4000);
    await settle();
    expect(callsTo(fetchMock, `${API}/imports/b1/summary`, "GET")).toHaveLength(reads);
    expect(callsTo(fetchMock, `${API}/accounts`, "GET").length).toBeGreaterThanOrEqual(2);
    wrapper.unmount();
  });

  it("previous upload hint", async () => {
    stubApi(
      base({
        [`POST ${API}/imports`]: receipt("b1", { batch_id: "b1" }),
        [`${API}/imports/b1/summary`]: summary({ previous_upload: { at: "2026-11-03T06:20:00+00:00", by_name: "王小明" } }),
      }),
    );
    await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "a.xlsx")]);
    expect(q("[data-testid=preview-previous]")?.textContent?.trim()).toBe("這份檔案在 11/3 14:20 由王小明匯入過");
  });

  it("attention three parts search does not save", async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const fetchMock = stubApi(
      base({
        [`${API}/orders/o1`]: { ...order(), status_raw: "待出貨", attention_params: { name: "藍色杯子", sku: "B-01" }, unified: {}, timeline: [], row_version: 7 },
        "/api/v1/inventory/items?q=%E8%97%8D%E8%89%B2&limit=10": { items: [{ id: "i1", code: "CUP-BLUE", name: "藍色馬克杯", archived_at: null }], next_cursor: null },
        [`POST ${API}/orders/o1/rematch`]: receipt("o1"),
      }),
    );
    await mountApp("/erp/channels?tab=attention");
    const row = q("[data-testid=attention-o1]")!;
    expect(row.querySelector("[data-testid=attention-problem]")?.textContent).toBe(TEXT.problem);
    expect(row.querySelector("[data-testid=attention-reason]")?.textContent).toBe(TEXT.reason);
    expect(row.querySelector("[data-testid=attention-fix]")?.textContent).toBe(TEXT.fix);

    const before = fetchMock.mock.calls.length;
    typeInto(row.querySelector("[data-testid=sku-query]"), "藍色");
    row.querySelector<HTMLFormElement>("[data-testid=sku-helper] form")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    expect(q("[data-testid=sku-result-CUP-BLUE]")?.textContent).toContain("藍色馬克杯");
    await click("[data-testid=sku-copy-CUP-BLUE]");
    expect(writeText).toHaveBeenCalledWith("CUP-BLUE");
    // 輔助框只讀商品（GET），不送任何寫入
    const helperCalls = fetchMock.mock.calls.slice(before);
    expect(helperCalls.length).toBeGreaterThan(0);
    for (const c of helperCalls) expect((c[1] as RequestInit | undefined)?.method ?? "GET").toBe("GET");

    await click("[data-testid=attention-rematch]");
    const [post] = callsTo(fetchMock, `${API}/orders/o1/rematch`);
    expect(bodyOf(post)).toEqual({});
    // 清單每列有 row_version（Task 11），直接用它，不再讀詳情
    expect(header(post, "If-Match-Record")).toBe("3");
    expect(callsTo(fetchMock, `${API}/orders/o1`, "GET")).toHaveLength(0);
    expect(q("[data-testid=attention-notice]")?.textContent).toBe("已重新比對。");
  });

  it("resolve requires a note", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/orders?limit=50&attention=any`]: { items: [order({ attention: "cancelled_after_shipped" })], next_cursor: null },
        [`${API}/orders/o1`]: { ...order({ attention: "cancelled_after_shipped" }), status_raw: null, attention_params: {}, unified: {}, timeline: [], row_version: 4 },
        [`POST ${API}/orders/o1/resolve`]: receipt("o1"),
      }),
    );
    await mountApp("/erp/channels?tab=attention");
    expect(q("[data-testid=sku-helper]")).toBeNull();
    await click("[data-testid=attention-resolve]");
    q<HTMLFormElement>("[data-testid=attention-resolve-form]")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    expect(q("[data-testid=attention-error]")?.textContent).toBe("請寫下怎麼處理的。");
    expect(callsTo(fetchMock, `${API}/orders/o1/resolve`)).toHaveLength(0);
    typeInto(q("[data-testid=attention-note]"), "已開立銷貨退回單");
    q<HTMLFormElement>("[data-testid=attention-resolve-form]")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settle();
    const [post] = callsTo(fetchMock, `${API}/orders/o1/resolve`);
    // 帶畫面上的待處理代碼（後端發現已經不是這一項時回 409）
    expect(bodyOf(post)).toEqual({ note: "已開立銷貨退回單", attention: "cancelled_after_shipped" });
    expect(header(post, "If-Match-Record")).toBe("3");
  });

  it("order timeline and sales link", async () => {
    stubApi(
      base({
        [`${API}/orders/o1`]: {
          ...order({ attention: "sku_unknown", sales_order: { id: "so1", doc_no: "SO-202611-0007" } }),
          status_raw: "待出貨",
          attention_params: { name: "藍色杯子", sku: "B-01", invoice_hint_invalid: "tax_id_invalid" },
          unified: { buyer: { name: "王**" , phone: "*******678" }, recipient: { name: "王**", phone: "*******678", address: null, cvs: { brand: "cvs_711", store_id: "", store_name: "台北門市" } }, lines: [{ external_line_id: "1", seller_sku: "B-01", name: "藍色杯子", quantity: "2", unit_price_cents: 52500 }] },
          timeline: [
            { at: "2026-11-18T09:00:00+08:00", kind: "revision", text: "上傳報表：收到訂單（待出貨）（後端）" },
            { at: "2026-11-19", kind: "shipment", text: "出貨單 SH-202611-0003：tcat 123（後端）" },
            { at: "2026-11-19", kind: "invoice", text: "發票 AB12345678（後端）" },
          ],
          row_version: 3,
        },
      }),
    );
    await mountApp("/erp/channels/orders/o1");
    expect(q("[data-testid=order-status]")?.textContent).toContain("待出貨（後端）");
    const items = document.querySelectorAll("[data-testid=order-timeline] li");
    expect(items).toHaveLength(3);
    expect(items[0].textContent).toContain("2026-11-18 09:00");
    expect(items[0].textContent).toContain("上傳報表：收到訂單（待出貨）（後端）");
    expect(items[1].textContent).toContain("2026-11-19");
    expect(items[2].textContent).toContain("發票 AB12345678（後端）");
    const link = q("[data-testid=order-sales-link]")!;
    expect(link.textContent).toBe("SO-202611-0007");
    expect(link.getAttribute("href")).toContain("/erp/sales/orders/so1");
    // 個資照後端遮蔽後的內容；被蓋住的發票資訊提醒
    expect(document.body.textContent).toContain("王**・*******678");
    expect(document.body.textContent).toContain("超商門市 台北門市");
    expect(document.body.textContent).not.toContain("cvs_711");
    expect(q("[data-testid=order-covered-hint]")?.textContent).toContain("tax_id_invalid");
    expect(document.body.textContent).toContain("2 × 525 元");
    // 貨號問題的搜尋框預先填好品名
    expect(q<HTMLInputElement>("[data-testid=sku-query]")?.value).toBe("藍色杯子");
  });

  it("read-only role sees no write buttons", async () => {
    stubApi(base({ "/api/v1/workspace/view": chnView(["channels:read"], "bookkeeper") }));
    await mountApp("/erp/channels?tab=attention");
    expect(q("[data-testid=attention-o1]")).not.toBeNull();
    expect(q("[data-testid=attention-rematch]")).toBeNull();
    expect(q("[data-testid=attention-resolve]")).toBeNull();
    expect(q("[data-testid=upload-zone]")).toBeNull();
    expect(q("[data-testid=channels-connect]")).toBeNull();
  });

  it("resolve from the list sends the expected attention and reloads when it changed", async () => {
    // 清單上看到的是「貨號找不到」，但訂單已經變成「出貨後取消」：後端以送出的待處理代碼判斷，回 409，清單重新讀取
    let listReads = 0;
    const fetchMock = stubApi(
      base({
        [`${API}/orders?limit=50&attention=any`]: () => {
          listReads++;
          return json(200, { items: [listReads === 1 ? order() : order({ attention: "cancelled_after_shipped", updated_at: "2026-11-18T10:00:00+08:00", row_version: 4, attention_actions: [{ code: "resolve", label: "標記已處理（後端）" }] })], next_cursor: null });
        },
        [`POST ${API}/orders/o1/resolve`]: err(409, "record_stale", "這筆訂單的待處理已經變了，請重新整理（後端）"),
      }),
    );
    await mountApp("/erp/channels?tab=attention");
    await click("[data-testid=attention-resolve]");
    typeInto(q("[data-testid=attention-note]"), "已補貨號");
    q<HTMLFormElement>("[data-testid=attention-resolve-form]")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settleUntil(() => expect(listReads).toBe(2));
    const [post] = callsTo(fetchMock, `${API}/orders/o1/resolve`);
    expect(bodyOf(post)).toEqual({ note: "已補貨號", attention: "sku_unknown" });
    expect(header(post, "If-Match-Record")).toBe("3");
    // 重新讀到的新待處理只能「標記已處理」（按鈕照後端的 attention_actions）
    expect(q("[data-testid=attention-rematch]")).toBeNull();
    expect(q("[data-testid=attention-resolve]")?.textContent?.trim()).toBe("標記已處理（後端）");
  });

  it("only the backend actions are offered per item", async () => {
    stubApi(
      base({
        [`${API}/orders?limit=50&attention=any`]: {
          items: [
            order(),
            order({ id: "o2", external_order_id: "2611180002", attention: "gift_line", attention_actions: [{ code: "resolve", label: "標記已處理（後端）" }] }),
          ],
          next_cursor: null,
        },
      }),
    );
    await mountApp("/erp/channels?tab=attention");
    const first = q("[data-testid=attention-o1]")!;
    expect(first.querySelector("[data-testid=attention-rematch]")?.textContent?.trim()).toBe("重新比對（後端）");
    expect(first.querySelector("[data-testid=attention-resolve]")?.textContent?.trim()).toBe("標記已處理（後端）");
    const second = q("[data-testid=attention-o2]")!;
    expect(second.querySelector("[data-testid=attention-rematch]")).toBeNull();
    expect(second.querySelector("[data-testid=attention-resolve]")).not.toBeNull();
  });

  it("card attention count filters by that account", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/orders?limit=50&attention=any&channel_account_id=ca1`]: { items: [order()], next_cursor: null },
      }),
    );
    const { router } = await mountApp("/erp/channels");
    await click("[data-testid=channel-card-attention-ca1]");
    expect(router.currentRoute.value.query).toMatchObject({ tab: "attention", account: "ca1" });
    expect(callsTo(fetchMock, `${API}/orders?limit=50&attention=any&channel_account_id=ca1`, "GET")).toHaveLength(1);
    expect(q("[data-testid=attention-o1]")).not.toBeNull();
    await click("[data-testid=attention-show-all]");
    expect(router.currentRoute.value.query.account).toBeUndefined();
    expect(callsTo(fetchMock, `${API}/orders?limit=50&attention=any`, "GET")).toHaveLength(1);
  });

  it("connection name comes from the backend label", async () => {
    stubApi(base({ [`${API}/accounts`]: { items: [account({ connection: "push", connection_label: "推播（後端）" }), account({ channel_account_id: "ca3", connection: "push", connection_label: "" })] } }));
    await mountApp("/erp/channels");
    expect(q("[data-testid=channel-card-ca1] [data-testid=channel-card-connection]")?.textContent).toBe("連線方式：推播（後端）");
    // 後端沒有名稱時照原值顯示，不留白
    expect(q("[data-testid=channel-card-ca3] [data-testid=channel-card-connection]")?.textContent).toBe("連線方式：push");
  });

  it("card shows the backend status label when disconnected or failing", async () => {
    const disconnected = "已中斷：平台拒絕了憑證，請確認授權後按「恢復同步」（後端）";
    const failing = "同步中：最近有訂單無法寫入（最近一張是平台訂單 API-5001）（後端）";
    stubApi(
      base({
        [`${API}/accounts`]: {
          items: [
            account({ status: "disconnected", status_label: disconnected }),
            account({ channel_account_id: "ca2", status: "active", status_label: failing, ingest_failures: { count: 2, last_external_order_id: "API-5001", last_code: "fields_invalid" } }),
            account({ channel_account_id: "ca3", status: "active", status_label: "同步中（後端）", ingest_failures: null }),
            account({ channel_account_id: "ca4", status: "paused", status_label: "已暫停（後端）" }),
          ],
        },
      }),
    );
    await mountApp("/erp/channels");
    expect(q("[data-testid=channel-card-ca1] [data-testid=channel-card-status]")?.textContent).toBe(disconnected);
    expect(q("[data-testid=channel-card-ca2] [data-testid=channel-card-status]")?.textContent).toBe(failing);
    // 一切正常時不多一行狀態
    expect(q("[data-testid=channel-card-ca3] [data-testid=channel-card-status]")).toBeNull();
    expect(q("[data-testid=channel-card-ca4] [data-testid=channel-card-status]")?.textContent).toBe("已暫停（後端）");
  });

  it("order page reloads after a stale action", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/orders/o1`]: { ...order(), status_raw: null, attention_params: {}, unified: {}, timeline: [], row_version: 3 },
        [`POST ${API}/orders/o1/rematch`]: err(409, "record_stale", "資料已被其他人修改，請重新整理後再改（後端）", { current_version: 4 }),
      }),
    );
    await mountApp("/erp/channels/orders/o1");
    expect(callsTo(fetchMock, `${API}/orders/o1`, "GET")).toHaveLength(1);
    await click("[data-testid=attention-rematch]");
    expect(q("[data-testid=attention-error]")?.textContent).toBe("資料已被其他人修改，請重新整理後再改（後端）");
    expect(callsTo(fetchMock, `${API}/orders/o1`, "GET")).toHaveLength(2);
  });

  it("confirm conflict re-reads the summary", async () => {
    const fetchMock = stubApi(
      base({
        [`POST ${API}/imports`]: receipt("b1", { batch_id: "b1" }),
        [`${API}/imports/b1/summary`]: summary(),
        "POST /api/v1/imports/batches/b1/confirm": err(409, "import_unresolved", "還有有問題的列，請修正檔案後重新上傳，或略過這些列（後端）", { rows: 1 }),
      }),
    );
    await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "a.xlsx")]);
    const before = callsTo(fetchMock, `${API}/imports/b1/summary`, "GET").length;
    await click("[data-testid=preview-confirm]");
    expect(q("[data-testid=preview-error]")?.textContent).toBe("還有有問題的列，請修正檔案後重新上傳，或略過這些列（後端）");
    expect(callsTo(fetchMock, `${API}/imports/b1/summary`, "GET")).toHaveLength(before + 1);
    expect(q("[data-testid=preview-confirm]")).not.toBeNull();
  });

  it("progress polling stops on unmount and after a client error", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    let gone = false;
    const writing = summary({ status: "committed", progress: { status: "running", total: 120, done: 50, failed: 0 } });
    const fetchMock = stubApi(
      base({
        [`POST ${API}/imports`]: (_url: string, init: RequestInit) => {
          const name = (JSON.parse(String(init.body)) as Obj).file_name;
          return json(200, receipt(name === "a.xlsx" ? "b1" : "b2", { batch_id: name === "a.xlsx" ? "b1" : "b2" }));
        },
        [`${API}/imports/b1/summary`]: writing,
        [`${API}/imports/b2/summary`]: () => (gone ? json(404, { error: { code: "import_batch_missing", message: "找不到這批匯入資料（後端）" } }) : json(200, { ...writing, batch_id: "b2" })),
      }),
    );
    const { wrapper } = await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "a.xlsx"), new File(["y"], "b.xlsx")]);
    expect(q("[data-testid=preview-b1] [data-testid=preview-progress]")?.textContent).toBe("已寫入 50／120");

    // 讀不到（4xx）就停，並說明
    gone = true;
    await vi.advanceTimersByTimeAsync(2000);
    await settle();
    expect(q("[data-testid=preview-b2] [data-testid=preview-poll-stopped]")).not.toBeNull();
    expect(q("[data-testid=preview-b2] [data-testid=preview-error]")?.textContent).toBe("找不到這批匯入資料（後端）");
    const b2Reads = callsTo(fetchMock, `${API}/imports/b2/summary`, "GET").length;

    // 卸載後不再讀
    wrapper.unmount();
    const b1Reads = callsTo(fetchMock, `${API}/imports/b1/summary`, "GET").length;
    await vi.advanceTimersByTimeAsync(6000);
    expect(callsTo(fetchMock, `${API}/imports/b1/summary`, "GET")).toHaveLength(b1Reads);
    expect(callsTo(fetchMock, `${API}/imports/b2/summary`, "GET")).toHaveLength(b2Reads);
  });

  it("progress polling treats 429 as transient", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"], shouldAdvanceTime: true });
    let mode: "busy" | "done" = "busy";
    const writing = summary({ status: "committed", progress: { status: "running", total: 120, done: 50, failed: 0 } });
    const fetchMock = stubApi(
      base({
        [`POST ${API}/imports`]: receipt("b1", { batch_id: "b1" }),
        [`${API}/imports/b1/summary`]: () => {
          const reads = callsTo(fetchMock, `${API}/imports/b1/summary`, "GET").length;
          if (reads === 1) return json(200, writing);
          if (mode === "busy") return json(429, { error: { code: "rate_limited", message: "請求太頻繁，請稍後再試（後端）" } });
          return json(200, summary({ status: "committed", progress: { status: "done", total: 120, done: 120, failed: 0 } }));
        },
      }),
    );
    const { wrapper } = await mountApp("/erp/channels");
    await pickFiles([new File(["x"], "a.xlsx")]);
    expect(q("[data-testid=preview-progress]")?.textContent).toBe("已寫入 50／120");
    // 429 不是永久錯誤：不停止輪詢
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(callsTo(fetchMock, `${API}/imports/b1/summary`, "GET").length).toBeGreaterThanOrEqual(2));
    expect(q("[data-testid=preview-poll-stopped]")).toBeNull();
    mode = "done";
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(q("[data-testid=preview-result]")?.textContent).toContain("寫入 120 筆"));
    expect(q("[data-testid=preview-poll-stopped]")).toBeNull();
    wrapper.unmount();
  });

  it("worker paused banner", async () => {
    stubApi(base({}, { ...PROD_HEALTH, worker_ok: false }));
    await mountApp("/erp/channels");
    expect(document.body.textContent).toContain("背景同步暫停中，請聯絡系統管理員");
  });
});
