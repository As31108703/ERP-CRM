import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { LogConsignment } from "../src/api/types";
import { printGroups } from "../src/modules/logistics/production/logisticsApi";
import ImportWizard from "../src/modules/shared/production/ImportWizard.vue";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { err } from "./erpDocHarness";
import { hold } from "./quiet";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";
import "../src/modules/logistics/production/ShippingPage.vue";
import "../src/modules/logistics/production/LogisticsAccountWizard.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

const API = "/api/v1/logistics";
type Obj = Record<string, unknown>;

/** 啟用物流模組的公司（SP5 Task 11：`logistics:read` 所有角色、`logistics:write` 老闆／業務／倉管、`logistics:manage` 老闆）。 */
const LOG_MODULES = ["crm", "inventory", "purchasing", "sales", "channels", "logistics"];
function logView(extra: string[] = ["channels:read", "logistics:read", "logistics:write", "logistics:manage"], role: Parameters<typeof roleView>[0] = "owner") {
  const view = roleView(role, C1, "csrf-view", LOG_MODULES);
  return { ...view, permissions: [...view.permissions, ...extra] };
}
const receipt = (result: string, over: Obj = {}) => ({ result, replayed: false, version: 5, csrf: "csrf-view", receipt: { version: 5 }, ...over });

function logAccount(over: Obj = {}): Obj {
  return {
    id: "la1",
    provider: "ecpay",
    provider_label: "綠界科技（後端）",
    display_name: "綠界超商",
    merchant_ref: null,
    environment: "test",
    environment_label: "測試環境（後端）",
    connection: "api",
    connection_label: "API 自動建單（後端）",
    status: "active",
    status_label: "使用中（後端）",
    services: [
      { value: "cvs_c2c", label: "超商取貨（店到店）（後端）" },
      { value: "cvs_b2c", label: "超商取貨（大宗寄倉）（後端）" },
    ],
    b2c_verified: false,
    capabilities: ["create", "cvs_map", "print", "status_poll", "status_push"],
    credential: { configured: true, last4: "AB12" },
    credential_fields: [
      { name: "merchant_id", label: "特店編號（後端）", hint: "綠界廠商後台（後端）" },
      { name: "hash_key", label: "HashKey（後端）", hint: null },
      { name: "hash_iv", label: "HashIV（後端）", hint: null },
    ],
    actions: { pause: true, resume: false, set_credentials: true },
    updated_at: "2026-11-19T01:00:00Z",
    row_version: 1,
    push_reachable: true,
    poll_note: null,
    ...over,
  };
}

const CARRIERS = [
  { carrier: "tcat", label: "黑貓宅急便（後端）", tracking_url: "https://www.t-cat.com.tw/inquire/trace.aspx", attachable: true, tracking_file: true },
  { carrier: "hct", label: "新竹物流（後端）", tracking_url: "https://www.hct.com.tw/Search/SearchGoods_n.aspx", attachable: true, tracking_file: true },
  { carrier: "cvs_family", label: "全家（後端）", tracking_url: null, attachable: true, tracking_file: false },
  { carrier: "platform", label: "平台物流（後端）", tracking_url: null, attachable: false, tracking_file: false },
  { carrier: "other", label: "其他物流（後端）", tracking_url: null, attachable: true, tracking_file: true },
];

/** `GET /api/v1/logistics/providers`（T15 修正輪）：選項、名稱、憑證欄位與「去哪裡找」都來自後端。 */
const PROVIDERS = [
  {
    provider: "ecpay",
    label: "綠界科技（後端）",
    capabilities: ["create", "cvs_map", "print", "status_poll", "status_push"],
    services: [
      { value: "cvs_c2c", label: "超商取貨（店到店）（後端）", needs_sender_cell: true, needs_b2c_verification: false },
      { value: "cvs_b2c", label: "超商取貨（大宗寄倉）（後端）", needs_sender_cell: false, needs_b2c_verification: true },
    ],
    environments: [
      { value: "test", label: "測試環境（後端）", hint: "先試著建單，不會真的寄出（後端）" },
      { value: "live", label: "正式環境（後端）", hint: null },
    ],
    connections: [
      { value: "api", label: "API 自動建單（後端）" },
      { value: "file", label: "自行建單後帶回單號（後端）" },
    ],
    credential_fields: [
      { name: "merchant_id", label: "特店編號（後端）", hint: "綠界廠商後台「廠商專區 → 廠商基本資料」（後端）" },
      { name: "hash_key", label: "HashKey（後端）", hint: "系統介接設定的 HashKey（後端）" },
      { name: "hash_iv", label: "HashIV（後端）", hint: null },
    ],
    account_creatable: true,
  },
  { provider: "tcat", label: "黑貓宅急便（後端）", capabilities: ["file_tracking"], services: [{ value: "home", label: "宅配（後端）", needs_sender_cell: false, needs_b2c_verification: false }], environments: [], connections: [{ value: "file", label: "自行建單後帶回單號（後端）" }], credential_fields: [], account_creatable: true },
  { provider: "platform", label: "平台物流（後端）", capabilities: ["file_tracking"], services: [], environments: [], connections: [{ value: "file", label: "自行建單後帶回單號（後端）" }], credential_fields: [], account_creatable: false },
  { provider: "manual", label: "自行輸入單號（後端）", capabilities: ["file_tracking"], services: [], environments: [], connections: [{ value: "file", label: "自行建單後帶回單號（後端）" }], credential_fields: [], account_creatable: false },
];

function toShip(n: number, over: Obj = {}): Obj {
  return {
    channel_order_id: `co${n}`,
    external_order_id: `W${String(n).padStart(4, "0")}`,
    account_label: "自家官網",
    group: "cvs",
    recipient_name: "王小明",
    cvs_store: { brand: "cvs_family", store_id: "F001", store_name: "中和店" },
    cod_amount: null,
    sales_order: { id: `so${n}`, doc_no: `SO-202611-${String(n).padStart(4, "0")}` },
    ...over,
  };
}

function consignment(id: string, over: Obj = {}): Obj {
  const status = (over.status as string | undefined) ?? "created";
  return {
    // 後端的 creating／can_print（測試資料依狀態給預設值；個別測試可以覆寫）
    creating: status === "requested",
    can_print: status === "created",
    id,
    channel_order_id: "co1",
    external_order_id: "W0001",
    sales_order: { id: "so1", doc_no: "SO-202611-0001" },
    shipment_id: "sh1",
    provider: "ecpay",
    provider_label: "綠界科技（後端）",
    carrier: "cvs_family",
    carrier_label: "全家（後端）",
    service: "cvs_c2c",
    service_label: "超商取貨（店到店）（後端）",
    tracking_number: null,
    cvs_payment_no: null,
    cvs_store: { brand: "cvs_family", store_id: "F001", store_name: "中和店" },
    cod_amount: null,
    status: "created",
    status_label: "已建立（後端）",
    label: "已建立寄件單（全家 F123）（後端）",
    tracking_url: null,
    created_at: "2026-11-19T02:00:00Z",
    closed_at: null,
    last_error: null,
    label_printed_at: null,
    can_void: false,
    void_hint: null,
    row_version: 2,
    ...over,
  };
}

const EMPTY_PAGE = { items: [], next_cursor: null };

function base(over: Obj = {}): Obj {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": logView(),
    [`${API}/accounts`]: { items: [logAccount()] },
    [`${API}/carriers`]: CARRIERS,
    [`${API}/providers`]: PROVIDERS,
    [`${API}/to-ship?group=cvs`]: { items: [toShip(1)] },
    [`${API}/to-ship?group=home`]: { items: [toShip(7, { group: "home", cvs_store: null })] },
    [`${API}/to-ship?group=platform`]: { items: [toShip(9, { group: "platform", cvs_store: null, account_label: "蝦皮主店", external_order_id: "SP2611190009" })] },
    [`${API}/consignments?group=cvs`]: EMPTY_PAGE,
    [`${API}/consignments?group=home`]: EMPTY_PAGE,
    [`${API}/consignments?group=platform`]: EMPTY_PAGE,
    "/api/v1/imports/logistics_tracking/info": { extensions: [".xlsx", ".csv"], formats_label: "Excel 或 CSV（後端）" },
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
function choose(sel: string, value: string): void {
  const el = q<HTMLSelectElement>(sel)!;
  el.value = value;
  el.dispatchEvent(new Event("change"));
}
function check(sel: string): void {
  const el = q<HTMLInputElement>(sel)!;
  el.checked = !el.checked;
  el.dispatchEvent(new Event("change"));
}
function enter(sel: string): void {
  q(sel)!.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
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

/** 超商分頁勾一張、選寄送方式、建立寄件單。 */
async function startBatch(): Promise<void> {
  await mountApp("/erp/logistics/shipping");
  check("[data-testid=cvs-select-all]");
  await settle();
  await click("[data-testid=cvs-create-open]");
  choose("[data-testid=cvs-service]", "cvs_c2c");
  await settle();
  await click("[data-testid=cvs-create-submit]");
}

describe("shipping page", () => {
  it("grouped tabs", async () => {
    stubApi(
      base({
        [`${API}/consignments?group=platform`]: { items: [consignment("c9", { provider: "platform", carrier: "platform", external_order_id: "SP2611190008", tracking_number: "TW2611190008", label: "已出貨（平台物流 TW2611190008）（後端）" })], next_cursor: null },
      }),
    );
    const { router } = await mountApp("/erp/logistics/shipping");
    // 物流帳號照後端名稱
    expect(q("[data-testid=shipping-account-la1]")?.textContent).toContain("綠界科技（後端）・API 自動建單（後端）・使用中（後端）");
    expect(q("[data-testid=shipping-account-la1]")?.textContent).toContain("已設定（末四碼 AB12）");
    // 三個分頁，預設超商；門市品牌用後端業者名稱，不顯示代碼
    // 切換按鈕是一般按鈕（aria-pressed），不是沒有分頁內容區的 role=tab
    expect(document.querySelectorAll("[role=tab]")).toHaveLength(0);
    const switches = Array.from(document.querySelectorAll("[data-testid^=shipping-tab-]"));
    expect(switches.map((t) => t.textContent?.trim())).toEqual(["超商", "宅配", "平台物流"]);
    expect(switches.map((t) => t.getAttribute("aria-pressed"))).toEqual(["true", "false", "false"]);
    expect(q("[data-testid=cvs-row-co1]")?.textContent).toContain("全家（後端）中和店");
    expect(document.body.textContent).not.toContain("cvs_family");

    await click("[data-testid=shipping-tab-home]");
    expect(router.currentRoute.value.query.tab).toBe("home");
    expect(q("[data-testid=home-row-co7]")?.textContent).toContain("SO-202611-0007");
    expect(q("[data-testid=cvs-panel]")).toBeNull();

    await click("[data-testid=shipping-tab-platform]");
    await settleUntil(() => expect(q("[data-testid=consignment-c9]")).not.toBeNull());
    expect(q("[data-testid=consignment-c9]")?.textContent).toContain("SP2611190008");
    expect(q("[data-testid=consignment-c9]")?.textContent).toContain("TW2611190008");
    expect(q("[data-testid=consignment-c9] [data-testid=consignment-label]")?.textContent).toBe("已出貨（平台物流 TW2611190008）（後端）");
    expect(q("[data-testid=platform-row-co9]")?.textContent).toContain("SP2611190009");
    // 側欄「通路」分組有出貨頁
    expect(q("[data-testid=nav-group-channels]")?.textContent).toContain("出貨");
  });

  it("void shows the backend hint before and after", async () => {
    const HINT = "作廢後這個單號就可以用在別張訂單；原出貨單上的單號不會清除，請帶回正確的單號。（後端）";
    let voided = false;
    const fetchMock = stubApi(
      base({
        [`${API}/consignments?group=cvs`]: () =>
          json(200, {
            items: [
              voided ? consignment("c1", { status: "void", label: "託運單已作廢（後端）" }) : consignment("c1", { can_void: true, void_hint: HINT }),
              consignment("c2", { external_order_id: "W0002", can_void: false, status: "void", label: "託運單已作廢（後端）", last_error: "綠界已成立這張寄件單，請到綠界後台取消（後端）" }),
            ],
            next_cursor: null,
          }),
        [`POST ${API}/consignments/c1/void`]: () => {
          voided = true;
          return json(200, receipt("c1"));
        },
      }),
    );
    await mountApp("/erp/logistics/shipping");
    await settleUntil(() => expect(q("[data-testid=consignment-c1]")).not.toBeNull());
    expect(q("[data-testid=consignment-c1] [data-testid=consignment-void-hint]")?.textContent).toBe(HINT);
    // 後端說不能作廢的沒有按鈕；有白話錯誤時照登
    expect(q("[data-testid=consignment-void-c2]")).toBeNull();
    expect(q("[data-testid=consignment-c2] [data-testid=consignment-last-error]")?.textContent).toBe("綠界已成立這張寄件單，請到綠界後台取消（後端）");
    expect(q("[data-testid=consignment-c1] [data-testid=consignment-last-error]")).toBeNull();
    await click("[data-testid=consignment-void-c1]");
    const [post] = callsTo(fetchMock, `${API}/consignments/c1/void`);
    expect(header(post, "If-Match-Record")).toBe("2");
    await settleUntil(() => expect(q("[data-testid=consignment-notice]")?.textContent).toBe(`託運單已作廢。${HINT}`));
    expect(q("[data-testid=consignment-void-c1]")).toBeNull();
  });

  it("cvs batch create then print", async () => {
    const ids = Array.from({ length: 20 }, (_, i) => `c${i + 1}`);
    const orders = Array.from({ length: 20 }, (_, i) => toShip(i + 1));
    let created = false;
    const fetchMock = stubApi(
      base({
        [`${API}/to-ship?group=cvs`]: () => json(200, { items: created ? [] : orders }),
        [`POST ${API}/consignments/batch`]: () => {
          created = true;
          return json(200, receipt(ids[0], { consignment_ids: ids }));
        },
        // 前 12 張是全家、後 8 張是 7-ELEVEN：要分兩次列印（Task 15 不接受混在一起）
        [`${API}/consignments?group=cvs`]: () =>
          json(200, {
            items: created
              ? ids.map((id, i) =>
                  consignment(id, {
                    external_order_id: `W${String(i + 1).padStart(4, "0")}`,
                    label: `已建立寄件單（全家 F${i}）（後端）`,
                    ...(i >= 12 ? { carrier: "cvs_711", carrier_label: "7-ELEVEN（後端）" } : {}),
                  }),
                )
              : [],
            next_cursor: null,
          }),
        [`POST ${API}/consignments/print`]: () => {
          order.push("fetch");
          return new Response("<html><body><h1>標籤</h1><script>window.print()</script></body></html>", { status: 200, headers: { "Content-Type": "text/html; charset=utf-8" } });
        },
      }),
    );
    const order: string[] = [];
    const tabs: { location: { href: string }; opener: unknown; close: () => void }[] = [];
    const open = vi.spyOn(window, "open").mockImplementation(() => {
      order.push("open");
      const tab = { location: { href: "" }, opener: {} as unknown, close: vi.fn() };
      tabs.push(tab);
      return tab as unknown as Window;
    });
    const blobs: Blob[] = [];
    vi.stubGlobal("URL", Object.assign(Object.create(URL), URL, { createObjectURL: vi.fn((b: Blob) => (blobs.push(b), "blob:label-1")), revokeObjectURL: vi.fn() }));

    await mountApp("/erp/logistics/shipping");
    expect(document.querySelectorAll("[data-testid^=cvs-row-]")).toHaveLength(20);
    check("[data-testid=cvs-select-all]");
    await settle();
    await click("[data-testid=cvs-create-open]");
    // 只有一個可以建單的帳號時預選
    expect(q<HTMLSelectElement>("[data-testid=cvs-account]")?.value).toBe("la1");
    const services = Array.from(document.querySelectorAll("[data-testid=cvs-service] option")).map((o) => o.textContent);
    expect(services).toContain("超商取貨（店到店）（後端）");
    choose("[data-testid=cvs-service]", "cvs_c2c");
    await settle();
    await click("[data-testid=cvs-create-submit]");

    const posts = callsTo(fetchMock, `${API}/consignments/batch`);
    expect(posts).toHaveLength(1);
    expect(bodyOf(posts[0])).toEqual({ channel_order_ids: orders.map((o) => o.channel_order_id), logistics_account_id: "la1", service: "cvs_c2c" });
    await settleUntil(() => expect(q("[data-testid=cvs-print]")).not.toBeNull());
    expect(q("[data-testid=cvs-progress]")?.textContent).toContain("建立進度：20／20");
    expect(q("[data-testid=cvs-progress-c3]")?.textContent).toContain("已建立寄件單（全家 F2）（後端）");
    // 依物流業者＋寄送方式分組，每組一個按鈕（名稱是後端的）
    const family = q("[data-testid=cvs-print-cvs_family-cvs_c2c]")!;
    const seven = q("[data-testid=cvs-print-cvs_711-cvs_c2c]")!;
    expect(family.textContent).toContain("全家（後端）・超商取貨（店到店）（後端）（12 張）");
    expect(seven.textContent).toContain("7-ELEVEN（後端）・超商取貨（店到店）（後端）（8 張）");

    await click("[data-testid=cvs-print-cvs_family-cvs_c2c]");
    await settleUntil(() => expect(tabs[0]?.location.href).toBe("blob:label-1"));
    // 先開分頁（按下的當下）再送出列印
    expect(order.slice(0, 2)).toEqual(["open", "fetch"]);
    await click("[data-testid=cvs-print-cvs_711-cvs_c2c]");
    await settleUntil(() => expect(tabs[1]?.location.href).toBe("blob:label-1"));
    expect(order).toEqual(["open", "fetch", "open", "fetch"]);
    expect(open).toHaveBeenCalledTimes(2);
    const prints = callsTo(fetchMock, `${API}/consignments/print`);
    expect(prints).toHaveLength(2);
    expect(bodyOf(prints[0])).toEqual({ ids: ids.slice(0, 12) });
    expect(bodyOf(prints[1])).toEqual({ ids: ids.slice(12) });
    expect(header(prints[0], "x-csrf-token")).toBeTruthy();
    // 物流商的 HTML 放進完全不允許程式碼、也不是本系統來源的 sandbox iframe，外層沒有程式碼
    const page = await new Promise<string>((resolve) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result));
      r.readAsText(blobs[0]);
    });
    expect(page).toContain('<iframe sandbox=""');
    expect(page).not.toContain("allow-scripts");
    expect(page).not.toContain("allow-same-origin");
    expect(page).toContain("&lt;h1&gt;標籤&lt;/h1&gt;");
    expect(page).not.toMatch(/<script/);
  });

  it("cvs progress waits through requested and 429 then prints", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], shouldAdvanceTime: true });
    let reads = 0;
    let state: "requested" | "busy" | "created" = "requested";
    const fetchMock = stubApi(
      base({
        [`POST ${API}/consignments/batch`]: receipt("c1", { consignment_ids: ["c1", "c2"] }),
        [`${API}/consignments?group=cvs`]: () => {
          reads++;
          if (state === "busy") return json(429, { error: { code: "rate_limited", message: "請求太頻繁（後端）" } });
          return json(200, {
            items: [
              consignment("c1", { status: state, label: state === "created" ? "已建立寄件單（後端）" : "建立中（後端）" }),
              consignment("c2", { external_order_id: "W0002", status: "failed", label: "寄件單建立失敗（全家）（後端）" }),
            ],
            next_cursor: null,
          });
        },
      }),
    );
    await startBatch();
    await settleUntil(() => expect(q("[data-testid=cvs-progress-c1]")?.textContent).toContain("建立中（後端）"));
    expect(q("[data-testid=cvs-progress]")?.textContent).toContain("建立進度：1／2");
    expect(q("[data-testid=cvs-print]")).toBeNull();
    // 429 是暫時的：繼續讀
    state = "busy";
    const before = reads;
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(reads).toBe(before + 1));
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(reads).toBe(before + 2));
    expect(q("[data-testid=cvs-poll-stopped]")).toBeNull();
    state = "created";
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(q("[data-testid=cvs-print-cvs_family-cvs_c2c]")).not.toBeNull());
    // 只印建立成功的；失敗的照後端說明
    expect(q("[data-testid=cvs-print-cvs_family-cvs_c2c]")?.textContent).toContain("（1 張）");
    expect(q("[data-testid=cvs-progress-c2]")?.textContent).toContain("寄件單建立失敗（全家）（後端）");
    // 有結果之後不再讀
    const done = callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET").length;
    await vi.advanceTimersByTimeAsync(6000);
    await settle();
    expect(callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET").length).toBeLessThanOrEqual(done + 1);
  });

  it("cvs progress stops on a client error", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], shouldAdvanceTime: true });
    let gone = false;
    const fetchMock = stubApi(
      base({
        [`POST ${API}/consignments/batch`]: receipt("c1", { consignment_ids: ["c1"] }),
        [`${API}/consignments?group=cvs`]: () => (gone ? json(403, { error: { code: "permission_denied", message: "沒有權限（後端）" } }) : json(200, { items: [consignment("c1", { status: "requested", label: "建立中（後端）" })], next_cursor: null })),
      }),
    );
    await startBatch();
    await settleUntil(() => expect(q("[data-testid=cvs-progress-c1]")?.textContent).toContain("建立中（後端）"));
    gone = true;
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(q("[data-testid=cvs-poll-stopped]")).not.toBeNull());
    const stopped = callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET").length;
    await vi.advanceTimersByTimeAsync(6000);
    await settle();
    expect(callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET")).toHaveLength(stopped);
    expect(q("[data-testid=cvs-print-none]")).not.toBeNull();
  });

  it("cvs progress stops when leaving the tab", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], shouldAdvanceTime: true });
    const fetchMock = stubApi(
      base({
        [`POST ${API}/consignments/batch`]: receipt("c1", { consignment_ids: ["c1"] }),
        [`${API}/consignments?group=cvs`]: { items: [consignment("c1", { status: "requested", label: "建立中（後端）" })], next_cursor: null },
      }),
    );
    await startBatch();
    await settleUntil(() => expect(q("[data-testid=cvs-progress-c1]")).not.toBeNull());
    await click("[data-testid=shipping-tab-home]");
    const reads = callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET").length;
    await vi.advanceTimersByTimeAsync(6000);
    await settle();
    expect(callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET")).toHaveLength(reads);
  });

  it("cvs progress has a time limit and prints the created ones", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], shouldAdvanceTime: true });
    const fetchMock = stubApi(
      base({
        [`POST ${API}/consignments/batch`]: receipt("c1", { consignment_ids: ["c1", "c2"] }),
        [`${API}/consignments?group=cvs`]: { items: [consignment("c1"), consignment("c2", { external_order_id: "W0002", status: "requested", label: "建立中（後端）" })], next_cursor: null },
      }),
    );
    await startBatch();
    await settleUntil(() => expect(q("[data-testid=cvs-progress-c2]")?.textContent).toContain("建立中（後端）"));
    expect(q("[data-testid=cvs-print]")).toBeNull();
    vi.setSystemTime(Date.now() + 4 * 60 * 1000);
    await vi.advanceTimersByTimeAsync(2000);
    await settleUntil(() => expect(q("[data-testid=cvs-poll-timeout]")).not.toBeNull());
    expect(q("[data-testid=cvs-poll-timeout]")?.textContent).toContain("還有 1 張在建立中");
    expect(q("[data-testid=cvs-print-cvs_family-cvs_c2c]")?.textContent).toContain("（1 張）");
    const reads = callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET").length;
    await vi.advanceTimersByTimeAsync(6000);
    await settle();
    expect(callsTo(fetchMock, `${API}/consignments?group=cvs`, "GET")).toHaveLength(reads);
  });

  it("print groups split at 100 per carrier and service", () => {
    const family = Array.from({ length: 205 }, (_, i) => consignment(`f${i}`) as unknown as LogConsignment);
    const seven = consignment("s1", { carrier: "cvs_711", carrier_label: "7-ELEVEN（後端）" }) as unknown as LogConsignment;
    const groups = printGroups([...family.slice(0, 150), seven, ...family.slice(150)]);
    expect(groups.map((g) => [g.key, g.ids.length])).toEqual([
      ["cvs_family-cvs_c2c", 100],
      ["cvs_family-cvs_c2c-2", 100],
      ["cvs_family-cvs_c2c-3", 5],
      ["cvs_711-cvs_c2c", 1],
    ]);
    expect(groups[1].title).toBe("全家（後端）・超商取貨（店到店）（後端）（第 2 批）");
    expect(groups[3].title).toBe("7-ELEVEN（後端）・超商取貨（店到店）（後端）");
    expect(groups.slice(0, 3).flatMap((g) => g.ids)).toEqual(family.map((c) => c.id));
  });

  it("created consignments can be printed later from the list", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/consignments?group=cvs`]: {
          items: [consignment("c1"), consignment("c2", { carrier: "cvs_711", carrier_label: "7-ELEVEN（後端）" }), consignment("c3", { status: "in_transit", label: "已出貨（後端）" })],
          next_cursor: null,
        },
        [`POST ${API}/consignments/print`]: () => new Response("<p>標籤</p>", { status: 200, headers: { "Content-Type": "text/html" } }),
      }),
    );
    const tab = { location: { href: "" }, opener: {} as unknown, close: vi.fn() };
    vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    vi.stubGlobal("URL", Object.assign(Object.create(URL), URL, { createObjectURL: vi.fn(() => "blob:later"), revokeObjectURL: vi.fn() }));
    await mountApp("/erp/logistics/shipping");
    await settleUntil(() => expect(q("[data-testid=consignment-c1]")).not.toBeNull());
    // 只有已建立的可以勾
    expect(q("[data-testid=consignment-pick-c3]")).toBeNull();
    check("[data-testid=consignment-pick-c1]");
    await settle();
    check("[data-testid=consignment-pick-c2]");
    await settle();
    expect(q("[data-testid=consignment-print-cvs_family-cvs_c2c]")?.textContent).toContain("（1 張）");
    await click("[data-testid=consignment-print-cvs_711-cvs_c2c]");
    await settleUntil(() => expect(tab.location.href).toBe("blob:later"));
    expect(bodyOf(callsTo(fetchMock, `${API}/consignments/print`)[0])).toEqual({ ids: ["c2"] });
  });

  it("more than 100 orders are not sent", async () => {
    const fetchMock = stubApi(base({ [`${API}/to-ship?group=cvs`]: { items: Array.from({ length: 101 }, (_, i) => toShip(i + 1)) } }));
    await mountApp("/erp/logistics/shipping");
    check("[data-testid=cvs-select-all]");
    await settle();
    expect(q("[data-testid=cvs-too-many]")?.textContent).toContain("一次最多建立 100 張寄件單，目前選了 101 張");
    expect(q<HTMLButtonElement>("[data-testid=cvs-create-open]")?.disabled).toBe(true);
    check("[data-testid=cvs-pick-co101]");
    await settle();
    expect(q("[data-testid=cvs-too-many]")).toBeNull();
    expect(callsTo(fetchMock, `${API}/consignments/batch`)).toHaveLength(0);
  });

  it("cvs batch validation lists each order", async () => {
    stubApi(
      base({
        [`${API}/to-ship?group=cvs`]: { items: [toShip(1), toShip(2)] },
        [`POST ${API}/consignments/batch`]: () => json(422, { error: { code: "payload_invalid", message: "有 1 張訂單不能建立寄件單（後端）", detail: { rows: [{ channel_order_id: "co2", external_order_id: "SP-0002", code: "platform_logistics", message: "這張訂單由平台安排物流（後端）" }] } } }),
      }),
    );
    await mountApp("/erp/logistics/shipping");
    check("[data-testid=cvs-pick-co1]");
    await settle();
    check("[data-testid=cvs-pick-co2]");
    await settle();
    await click("[data-testid=cvs-create-open]");
    choose("[data-testid=cvs-service]", "cvs_c2c");
    await settle();
    await click("[data-testid=cvs-create-submit]");
    expect(q("[data-testid=cvs-create-error]")?.textContent).toBe("有 1 張訂單不能建立寄件單（後端）");
    expect(q("[data-testid=cvs-create-problems]")?.textContent).toContain("SP-0002：這張訂單由平台安排物流（後端）");
    expect(q("[data-testid=cvs-progress]")).toBeNull();
  });

  it("scan mode success and error", async () => {
    const play = vi.fn(() => Promise.resolve());
    const made: string[] = [];
    vi.stubGlobal(
      "Audio",
      class {
        constructor(src: string) {
          made.push(src);
        }
        play = play;
      },
    );
    const fetchMock = stubApi(
      base({
        [`POST ${API}/scan`]: (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as Obj;
          if (body.tracking_barcode === "TAKEN-1") return err(409, "tracking_taken", "這張託運單號已經用在訂單 A123")();
          return json(200, receipt("c1"));
        },
      }),
    );
    await mountApp("/erp/logistics/shipping?tab=home");
    await click("[data-testid=home-scan]");
    choose("[data-testid=home-carrier]", "tcat");
    await settle();
    const first = q<HTMLInputElement>("[data-testid=scan-order]")!;
    const second = q<HTMLInputElement>("[data-testid=scan-tracking]")!;
    expect(document.activeElement).toBe(first);
    expect(q("[data-testid=scan-mode]")?.textContent).toContain("刷單號・黑貓宅急便（後端）");

    typeInto(first, "SO-202611-0007");
    enter("[data-testid=scan-order]");
    await settle();
    expect(document.activeElement).toBe(second);
    typeInto(second, "907712345678");
    enter("[data-testid=scan-tracking]");
    await settleUntil(() => expect(q("[data-testid=scan-ok]")).not.toBeNull());
    const [post] = callsTo(fetchMock, `${API}/scan`);
    expect(bodyOf(post)).toEqual({ order_barcode: "SO-202611-0007", tracking_barcode: "907712345678", carrier: "tcat" });
    expect(q("[data-testid=scan-mode]")?.classList.contains("scan--ok")).toBe(true);
    expect(play).toHaveBeenCalledTimes(1);
    expect(made[0]).toMatch(/^data:audio\/wav;base64,/);
    expect(first.value).toBe("");
    expect(second.value).toBe("");
    expect(document.activeElement).toBe(first);

    typeInto(first, "SO-202611-0008");
    enter("[data-testid=scan-order]");
    typeInto(second, "TAKEN-1");
    enter("[data-testid=scan-tracking]");
    await settleUntil(() => expect(q("[data-testid=scan-error]")).not.toBeNull());
    expect(q("[data-testid=scan-error]")?.textContent).toBe("這張託運單號已經用在訂單 A123");
    expect(first.value).toBe("SO-202611-0008");
    expect(second.value).toBe("TAKEN-1");
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("scan input during a request is ignored and never resent", async () => {
    vi.stubGlobal("Audio", class { play() { return Promise.resolve(); } });
    let release: (() => void) | null = null;
    const fetchMock = stubApi(
      base({
        [`POST ${API}/scan`]: async (_url: string, init: RequestInit) => {
          const body = JSON.parse(String(init.body)) as Obj;
          if (body.tracking_barcode === "TRK1") await hold(new Promise<void>((r) => (release = r)));
          return json(200, receipt(String(body.tracking_barcode)));
        },
      }),
    );
    /** 鍵盤式掃描器：逐字打進目前焦點所在的欄位（唯讀時瀏覽器不收），最後按 Enter。 */
    function scanner(text: string): void {
      const el = document.activeElement as HTMLInputElement;
      for (const ch of text) {
        if (el.readOnly) continue;
        el.value += ch;
        el.dispatchEvent(new Event("input"));
      }
      el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    }
    await mountApp("/erp/logistics/shipping?tab=home");
    await click("[data-testid=home-scan]");
    choose("[data-testid=home-carrier]", "tcat");
    await settle();
    const first = q<HTMLInputElement>("[data-testid=scan-order]")!;
    const second = q<HTMLInputElement>("[data-testid=scan-tracking]")!;
    first.focus();
    scanner("SO1");
    await settle();
    expect(document.activeElement).toBe(second);
    scanner("TRK1");
    await settleUntil(() => expect(release).not.toBeNull());
    // 送出中：兩格唯讀；焦點仍在託運單號那一格時又刷了下一張訂單，字不會接上去，Enter 只提示處理中
    expect(first.readOnly).toBe(true);
    expect(second.readOnly).toBe(true);
    expect(document.activeElement).toBe(second);
    scanner("SO2");
    await settle();
    expect(second.value).toBe("TRK1");
    expect(q("[data-testid=scan-busy]")?.textContent).toContain("處理中");
    release!();
    await settleUntil(() => expect(q("[data-testid=scan-ok]")?.textContent).toContain("SO1 → TRK1"));
    // 成功：送出的那一組清空、焦點回到第一格、提示消失；沒有自動再送
    expect(first.value).toBe("");
    expect(second.value).toBe("");
    expect(first.readOnly).toBe(false);
    expect(document.activeElement).toBe(first);
    expect(q("[data-testid=scan-busy]")).toBeNull();
    await settle();
    const posts = callsTo(fetchMock, `${API}/scan`);
    expect(posts).toHaveLength(1);
    expect(bodyOf(posts[0])).toEqual({ order_barcode: "SO1", tracking_barcode: "TRK1", carrier: "tcat" });
  });

  it("scan mode stays quiet when audio is not allowed", async () => {
    vi.stubGlobal(
      "Audio",
      class {
        play() {
          return Promise.reject(new Error("NotAllowedError"));
        }
      },
    );
    stubApi(base({ [`POST ${API}/scan`]: receipt("c1") }));
    await mountApp("/erp/logistics/shipping?tab=home");
    await click("[data-testid=home-scan]");
    choose("[data-testid=home-carrier]", "hct");
    await settle();
    typeInto(q("[data-testid=scan-order]"), "W0007");
    typeInto(q("[data-testid=scan-tracking]"), "8012345678");
    enter("[data-testid=scan-tracking]");
    await settleUntil(() => expect(q("[data-testid=scan-ok]")).not.toBeNull());
    expect(q("[data-testid=scan-error]")).toBeNull();
  });

  it("tracking file import uses ImportWizard", async () => {
    const { wrapper } = await (async () => {
      stubApi(base());
      return mountApp("/erp/logistics/shipping?tab=home");
    })();
    const optionsNow = () => Array.from(document.querySelectorAll("[data-testid=home-carrier] option")).map((o) => o.textContent).slice(1);
    // 刷單號只列後端標為 attachable 的業者（名稱是後端的）
    await click("[data-testid=home-scan]");
    expect(optionsNow()).toEqual(["黑貓宅急便（後端）", "新竹物流（後端）", "全家（後端）", "其他物流（後端）"]);
    choose("[data-testid=home-carrier]", "cvs_family");
    await settle();
    // 單號檔只列 tracking_file 的業者；原本選的不在清單裡就清掉
    await click("[data-testid=home-upload]");
    expect(optionsNow()).toEqual(["黑貓宅急便（後端）", "新竹物流（後端）", "其他物流（後端）"]);
    expect(q<HTMLSelectElement>("[data-testid=home-carrier]")?.value).toBe("");
    expect(wrapper.findComponent(ImportWizard).exists()).toBe(false);
    choose("[data-testid=home-carrier]", "hct");
    await settle();
    const wizard = wrapper.findComponent(ImportWizard);
    expect(wizard.exists()).toBe(true);
    expect(wizard.props("kind")).toBe("logistics_tracking");
    expect(wizard.props("params")).toEqual({ carrier: "hct" });
  });

  it("read-only role has no write buttons", async () => {
    stubApi(base({ "/api/v1/workspace/view": logView(["channels:read", "logistics:read"], "bookkeeper"), [`${API}/consignments?group=cvs`]: { items: [consignment("c1", { can_void: true, void_hint: "說明（後端）" })], next_cursor: null } }));
    await mountApp("/erp/logistics/shipping");
    await settleUntil(() => expect(q("[data-testid=consignment-c1]")).not.toBeNull());
    expect(q("[data-testid=cvs-create-open]")).toBeNull();
    expect(q("[data-testid=cvs-select-all]")).toBeNull();
    expect(q("[data-testid=consignment-void-c1]")).toBeNull();
    expect(q("[data-testid=shipping-add-account]")).toBeNull();
    await click("[data-testid=shipping-tab-home]");
    expect(q("[data-testid=home-scan]")).toBeNull();
    expect(q("[data-testid=home-upload]")).toBeNull();
  });
});

describe("logistics account management", () => {
  it("skipped credentials can be set later, and a paused account resumed, from the shipping page", async () => {
    let status = "paused";
    let configured = false;
    const current = () =>
      logAccount({
        status,
        status_label: status === "active" ? "使用中（後端）" : "已暫停（後端）",
        credential: { configured, last4: configured ? "9Z8Y" : null },
        actions: { pause: status === "active", resume: status === "paused", set_credentials: true },
      });
    const fetchMock = stubApi(
      base({
        [`${API}/accounts`]: () => json(200, { items: [current()] }),
        [`POST ${API}/accounts/la1/resume`]: () => {
          status = "active";
          return json(200, receipt("la1"));
        },
        [`PUT ${API}/accounts/la1/credentials`]: () => {
          configured = true;
          return json(200, receipt("la1"));
        },
      }),
    );
    await mountApp("/erp/logistics/shipping");
    const row = "[data-testid=shipping-account-la1]";
    expect(q(row)?.textContent).toContain("尚未設定");
    expect(q("[data-testid=shipping-account-la1-pause]")).toBeNull();
    // 憑證還沒設定：「設定憑證」（欄位與說明是後端的 credential_fields）
    expect(q("[data-testid=shipping-account-la1-credentials]")?.textContent).toBe("設定憑證");
    await click("[data-testid=shipping-account-la1-credentials]");
    const form = q("[data-testid=shipping-account-la1-cred-form]")!;
    expect(form.textContent).toContain("去哪裡找：綠界廠商後台（後端）");
    typeInto(q("[data-testid=shipping-account-la1-cred-merchant_id]"), "3000001");
    typeInto(q("[data-testid=shipping-account-la1-cred-hash_key]"), "secret-key-777");
    typeInto(q("[data-testid=shipping-account-la1-cred-hash_iv]"), "secret-iv-7777");
    await settle();
    form.dispatchEvent(new Event("submit", { cancelable: true }));
    await settleUntil(() => expect(q(row)?.textContent).toContain("已設定（末四碼 9Z8Y）"));
    const [put] = callsTo(fetchMock, `${API}/accounts/la1/credentials`, "PUT");
    expect(bodyOf(put)).toEqual({ values: { merchant_id: "3000001", hash_key: "secret-key-777", hash_iv: "secret-iv-7777" } });
    expect(document.body.innerHTML).not.toContain("secret-key-777");
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("secret-key-777");
    expect(q("[data-testid=shipping-account-la1-credentials]")?.textContent).toBe("更新憑證");

    await click("[data-testid=shipping-account-la1-resume]");
    await settleUntil(() => expect(q("[data-testid=shipping-account-la1-pause]")).not.toBeNull());
    expect(callsTo(fetchMock, `${API}/accounts/la1/resume`)).toHaveLength(1);
    expect(q(row)?.textContent).toContain("使用中（後端）");
    expect(q("[data-testid=shipping-account-la1-resume]")).toBeNull();
  });

  it("rejected resume reloads and keeps the message; no actions means no buttons", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/accounts`]: { items: [logAccount({ status: "paused", actions: { pause: false, resume: true, set_credentials: false } }), logAccount({ id: "la2", actions: { pause: false, resume: false, set_credentials: false } })] },
        [`POST ${API}/accounts/la1/resume`]: err(409, "account_status", "這個物流帳號沒有暫停，不需要恢復（後端）"),
      }),
    );
    await mountApp("/erp/logistics/shipping");
    expect(q("[data-testid=shipping-account-la2-manage]")).toBeNull();
    const reads = callsTo(fetchMock, `${API}/accounts`, "GET").length;
    await click("[data-testid=shipping-account-la1-resume]");
    await settleUntil(() => expect(callsTo(fetchMock, `${API}/accounts`, "GET").length).toBeGreaterThan(reads));
    expect(q("[data-testid=shipping-account-la1-error]")?.textContent).toBe("這個物流帳號沒有暫停，不需要恢復（後端）");
  });

  it("consignment print and progress follow the backend flags", async () => {
    stubApi(
      base({
        // 狀態是 created，但後端說不能列印：沒有勾選框
        [`${API}/consignments?group=cvs`]: { items: [consignment("c1", { can_print: false }), consignment("c2")], next_cursor: null },
      }),
    );
    await mountApp("/erp/logistics/shipping");
    await settleUntil(() => expect(q("[data-testid=consignment-c2]")).not.toBeNull());
    expect(q("[data-testid=consignment-c1] input[type=checkbox]")).toBeNull();
    expect(q("[data-testid=consignment-c2] input[type=checkbox]")).not.toBeNull();
  });
});

describe("logistics account wizard", () => {
  it("ecpay wizard b2c and push unreachable notes", async () => {
    let configured = false;
    const fetchMock = stubApi(
      base({
        [`${API}/accounts`]: () => json(200, { items: [logAccount({ id: "la9", display_name: "綠界超商", credential: { configured, last4: configured ? "9Z8Y" : null }, push_reachable: false, poll_note: "貨態每 6 小時查詢一次。（後端）" })] }),
        [`POST ${API}/accounts`]: receipt("la9"),
        [`PUT ${API}/accounts/la9/credentials`]: () => {
          configured = true;
          return json(200, receipt("la9"));
        },
      }),
    );
    await mountApp("/erp/logistics/accounts/new");
    // 物流服務與寄送方式來自後端
    expect(q("[data-testid=lwiz-provider-ecpay]")?.textContent).toContain("綠界科技（後端）");
    // 後端標為不能建立物流帳號的（平台物流、自行輸入單號）不列出
    expect(Array.from(document.querySelectorAll("[data-testid^=lwiz-provider-]")).map((b) => b.getAttribute("data-testid"))).toEqual(["lwiz-provider-ecpay", "lwiz-provider-tcat"]);
    await click("[data-testid=lwiz-provider-ecpay]");
    expect(q("[data-testid=lwiz-basic]")?.textContent).toContain("超商取貨（大宗寄倉）（後端）");
    typeInto(q("[data-testid=lwiz-name]"), "綠界超商");
    expect(q("[data-testid=lwiz-b2c]")).toBeNull();
    // 綠界目前只開放超商取貨的寄件單（Task 15），不提供宅配
    expect(q("[data-testid=lwiz-service-home]")).toBeNull();
    check("[data-testid=lwiz-service-cvs_c2c]");
    await settle();
    check("[data-testid=lwiz-service-cvs_b2c]");
    await settle();
    // 大宗寄倉要先完成測標
    expect(q("[data-testid=lwiz-b2c]")?.textContent).toContain("測標");
    check("[data-testid=lwiz-b2c-verified]");
    await settle();
    // 勾了店到店：寄件人手機必填，沒填不送出（格式由後端檢查）
    typeInto(q("[data-testid=lwiz-sender-name]"), " 林老闆 ");
    expect(q("[data-testid=lwiz-basic]")?.textContent).toContain("寄件人手機（必填）");
    expect(q<HTMLInputElement>("[data-testid=lwiz-sender-phone]")?.required).toBe(true);
    await click("[data-testid=lwiz-create]");
    expect(q("[data-testid=lwiz-basic-error]")?.textContent).toContain("請填寄件人手機");
    expect(callsTo(fetchMock, `${API}/accounts`, "POST")).toHaveLength(0);
    typeInto(q("[data-testid=lwiz-sender-phone]"), "0912345678");
    await click("[data-testid=lwiz-create]");
    const [create] = callsTo(fetchMock, `${API}/accounts`);
    expect(bodyOf(create)).toEqual({
      provider: "ecpay",
      display_name: "綠界超商",
      connection: "api",
      services: ["cvs_c2c", "cvs_b2c"],
      environment: "test",
      b2c_verified: true,
      sender: { name: "林老闆", phone: "0912345678" },
    });

    // 每一欄都說明去綠界後台哪裡找
    const form = q("[data-testid=lwiz-cred-form]")!;
    // 欄位名稱與「去哪裡找」都是後端的（沒有 hint 的欄位不顯示）
    expect(form.textContent).toContain("特店編號（後端）");
    expect(form.textContent).toContain("去哪裡找：綠界廠商後台「廠商專區 → 廠商基本資料」（後端）");
    expect(form.querySelectorAll(".field__hint")).toHaveLength(2);
    expect(q("[data-testid=lwiz-cred-status]")?.textContent).toContain("尚未設定");
    typeInto(q("[data-testid=lwiz-cred-merchant_id]"), "3000001");
    typeInto(q("[data-testid=lwiz-cred-hash_key]"), "secret-key-001");
    typeInto(q("[data-testid=lwiz-cred-hash_iv]"), "secret-iv-0002");
    await settle();
    q<HTMLFormElement>("[data-testid=lwiz-cred-form]")!.dispatchEvent(new Event("submit", { cancelable: true }));
    await settleUntil(() => expect(q("[data-testid=lwiz-cred-status]")?.textContent).toContain("已設定（末四碼 9Z8Y）"));
    const [put] = callsTo(fetchMock, `${API}/accounts/la9/credentials`, "PUT");
    expect(bodyOf(put)).toEqual({ values: { merchant_id: "3000001", hash_key: "secret-key-001", hash_iv: "secret-iv-0002" } });
    // 輸入欄已清空，畫面上沒有任何憑證值
    for (const k of ["merchant_id", "hash_key", "hash_iv"]) expect(q<HTMLInputElement>(`[data-testid=lwiz-cred-${k}]`)?.value).toBe("");
    expect(document.body.textContent).not.toContain("secret-key-001");

    await click("[data-testid=lwiz-cred-next]");
    // 查詢間隔的說明句是後端的 poll_note
    expect(q("[data-testid=lwiz-poll-note]")?.textContent).toContain("貨態每 6 小時查詢一次。（後端）");
    expect(q("[data-testid=lwiz-summary]")?.textContent).toContain("綠界科技（後端）");
    // 物流憑證不落地（M9）
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("secret-key-001");
    expect(JSON.stringify({ ...sessionStorage })).not.toContain("secret-iv-0002");
  });

  it("environment options and required fields come from the backend", async () => {
    const providers = [
      {
        ...PROVIDERS[0],
        // 後端改了規則：店到店不要求手機、大宗寄倉不要求測標；環境只有一個選項
        services: [
          { value: "cvs_c2c", label: "超商取貨（店到店）（後端）", needs_sender_cell: false, needs_b2c_verification: false },
          { value: "cvs_b2c", label: "超商取貨（大宗寄倉）（後端）", needs_sender_cell: false, needs_b2c_verification: false },
        ],
        environments: [{ value: "live", label: "正式環境（後端）", hint: null }],
      },
    ];
    const fetchMock = stubApi(base({ [`${API}/providers`]: providers, [`POST ${API}/accounts`]: receipt("la9"), [`${API}/accounts`]: { items: [logAccount({ id: "la9" })] } }));
    await mountApp("/erp/logistics/accounts/new");
    await click("[data-testid=lwiz-provider-ecpay]");
    expect(Array.from(document.querySelectorAll("[data-testid^=lwiz-env-]")).map((e) => e.getAttribute("data-testid"))).toEqual(["lwiz-env-live"]);
    expect(q("[data-testid=lwiz-basic]")?.textContent).toContain("正式環境（後端）");
    check("[data-testid=lwiz-service-cvs_c2c]");
    check("[data-testid=lwiz-service-cvs_b2c]");
    await settle();
    expect(q("[data-testid=lwiz-b2c]")).toBeNull();
    expect(q("[data-testid=lwiz-basic]")?.textContent).not.toContain("寄件人手機（必填）");
    typeInto(q("[data-testid=lwiz-name]"), "綠界");
    await settle();
    await click("[data-testid=lwiz-create]");
    expect(bodyOf(callsTo(fetchMock, `${API}/accounts`)[0])).toMatchObject({ environment: "live", b2c_verified: false });
  });

  it("tcat wizard only needs name and customer code", async () => {
    const fetchMock = stubApi(
      base({
        [`${API}/accounts`]: { items: [logAccount({ id: "la5", provider: "tcat", provider_label: "黑貓宅急便（後端）", connection: "file", capabilities: ["file_tracking"], credential: null, services: [{ value: "home", label: "宅配（後端）" }] })] },
        [`POST ${API}/accounts`]: receipt("la5"),
      }),
    );
    await mountApp("/erp/logistics/accounts/new");
    await click("[data-testid=lwiz-provider-tcat]");
    expect(q("[data-testid=lwiz-cred-form]")).toBeNull();
    // 沒有 API 的物流商不在這裡建單，不問寄件人
    expect(q("[data-testid=lwiz-sender-phone]")).toBeNull();
    expect(q("[data-testid=lwiz-file-note]")?.textContent).toContain("上傳單號檔");
    expect(q("[data-testid=lwiz-file-note]")?.textContent).toContain("刷單號");
    typeInto(q("[data-testid=lwiz-name]"), "黑貓宅配");
    typeInto(q("[data-testid=lwiz-merchant-ref]"), "C123456");
    await settle();
    await click("[data-testid=lwiz-create]");
    expect(bodyOf(callsTo(fetchMock, `${API}/accounts`)[0])).toEqual({ provider: "tcat", display_name: "黑貓宅配", connection: "file", services: ["home"], merchant_ref: "C123456" });
    expect(q("[data-testid=lwiz-done]")).not.toBeNull();
    expect(q("[data-testid=lwiz-tracking-url]")?.getAttribute("href")).toBe("https://www.t-cat.com.tw/inquire/trace.aspx");
    expect(q("[data-testid=lwiz-tracking-url]")?.textContent).toContain("黑貓宅急便（後端）");
    expect(q("[data-testid=lwiz-poll-note]")).toBeNull();
  });
});
