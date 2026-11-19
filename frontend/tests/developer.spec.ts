import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { hold } from "./quiet";
import { err } from "./erpDocHarness";
import { json } from "./overviewHarness";
import { workspace } from "./pageHarness";
import { C1, roleView } from "./prodHarness";
import "../src/modules/developer/DeveloperPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/developer";
type Obj = Record<string, unknown>;

/** 啟用通路與開發者模組的公司（SP5 Task 3 的模組 `developer`，權限 `developer:manage`）。 */
const DEV_MODULES = ["crm", "inventory", "purchasing", "sales", "channels", "developer"];
function devView(perms: string[] = ["developer:manage"]) {
  const view = roleView("owner", C1, "csrf-view", DEV_MODULES);
  return { ...view, permissions: [...view.permissions, ...perms] };
}

/** `GET /api/v1/developer/options`（R-25）：權限範圍與 webhook 事件的名稱與預設都來自後端。 */
const OPTIONS = {
  scopes: [
    { value: "orders:write", label: "建立與取消訂單（後端）", default: true },
    { value: "orders:read", label: "查詢訂單（後端）", default: true },
    { value: "products:read", label: "查詢商品（後端）", default: true },
    { value: "inventory:read", label: "查詢可賣量（後端）", default: true },
    { value: "logistics:cvs_map", label: "超商選店（後端）", default: false },
    { value: "events:read", label: "補查事件（後端）", default: false },
  ],
  webhook_events: [
    { value: "order.accepted", label: "訂單成立（後端）" },
    { value: "order.shipped", label: "已出貨（後端）" },
  ],
  rotation_note: "輪換後會產生新的密鑰。新舊密鑰在 24 小時內都有效（後端）",
};

const SUMMARY = { orders_24h: 35, failures_24h: 0, last_order_at: "2026-11-18T09:00:00+08:00", endpoints_active: 1, worker_ok: true };
const DELIVERIES_URL = `${API}/deliveries?limit=50`;
const SECRET_KEY = `erp_live_AbCdEfGhIjKl_${"q".repeat(39)}WxYz`;

function keyRow(over: Obj = {}): Obj {
  return {
    id: "k1",
    name: "官網",
    prefix: "erp_live_AbCdEfGhIjKl",
    last4: "WxYz",
    scopes: ["orders:write", "orders:read", "products:read", "inventory:read"],
    ip_allowlist: [],
    return_url_hosts: [],
    channel_account_id: "ca1",
    expires_at: null,
    last_used_at: null,
    revoked_at: null,
    ...over,
  };
}

function endpoint(over: Obj = {}): Obj {
  return {
    id: "w1",
    url: "https://shop.example.com/erp-hook",
    events: ["order.accepted", "order.shipped"],
    status: "active",
    status_label: "啟用中（後端）",
    disabled_reason: null,
    consecutive_failure_since: null,
    previous_expires_at: null,
    created_at: "2026-11-10T10:00:00+08:00",
    actions: { test: true, rotate_secret: true, disable: true, enable: false },
    ...over,
  };
}

function delivery(over: Obj = {}): Obj {
  return {
    id: 1,
    event_id: "evt_01JABCDEFGHJKMNPQRSTVWXYZ0",
    event_type: "order.accepted",
    attempt: 1,
    status: "delivered",
    status_label: "已送達（後端）",
    last_status_code: 200,
    last_error: null,
    last_response_excerpt: "ok",
    next_attempt_at: null,
    delivered_at: "2026-11-18T09:00:01+08:00",
    created_at: "2026-11-18T09:00:00+08:00",
    can_redeliver: false,
    ...over,
  };
}

function prodBase(over: Obj = {}, health: Obj = PROD_HEALTH): Obj {
  return {
    "/api/health": health,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": devView(),
    [`${API}/options`]: OPTIONS,
    [`${API}/summary`]: SUMMARY,
    [`${API}/keys`]: { items: [] },
    [`${API}/webhooks`]: { items: [] },
    [DELIVERIES_URL]: { items: [], next_cursor: null },
    ...over,
  };
}

const q = <T extends Element = HTMLElement>(sel: string) => document.querySelector(sel) as T | null;
const typeInto = (el: Element | null, value: string) => {
  const input = el as HTMLInputElement;
  input.value = value;
  input.dispatchEvent(new Event("input"));
};
async function click(sel: string): Promise<void> {
  const el = q(sel);
  if (!el) throw new Error(`找不到 ${sel}`);
  el.click();
  await settle();
}
async function submit(sel: string): Promise<void> {
  const form = q<HTMLFormElement>(sel);
  if (!form) throw new Error(`找不到 ${sel}`);
  form.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
}

describe("developer page", () => {
  it("key shown once with copy and confirm", async () => {
    let created = false;
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const fetchMock = stubApi(
      prodBase({
        [`${API}/keys`]: (_url: string, init: RequestInit) => {
          if ((init.method ?? "GET") === "POST") {
            created = true;
            return new Response(JSON.stringify({ result: "k1", reveal: { key: SECRET_KEY }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } }), { status: 200 });
          }
          return new Response(JSON.stringify({ items: created ? [keyRow()] : [] }), { status: 200 });
        },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    await click("[data-testid=key-new]");
    typeInto(q("[data-testid=key-name]"), "官網");
    typeInto(q("[data-testid=key-ip]"), "203.0.113.5\n198.51.100.0/24");
    await submit("[data-testid=key-create-form]");

    const [post] = callsTo(fetchMock, `${API}/keys`, "POST");
    expect(bodyOf(post)).toEqual({ name: "官網", scopes: ["orders:write", "orders:read", "products:read", "inventory:read"], ip_allowlist: ["203.0.113.5", "198.51.100.0/24"], return_url_hosts: [] });

    // 金鑰只顯示這一次：原文、複製與必勾的「我已妥善保存」
    expect(q("[data-testid=secret-value]")?.textContent).toBe(SECRET_KEY);
    const close = q<HTMLButtonElement>("[data-testid=secret-close]")!;
    expect(close.disabled).toBe(true);
    // 沒勾就按 Esc 或右上角的關閉也關不掉
    q("[role=dialog]")!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await settle();
    expect(q("[data-testid=secret-value]")).not.toBeNull();
    await click(".dlg__close");
    expect(q("[data-testid=secret-value]")).not.toBeNull();
    q(".dlg-backdrop")!.dispatchEvent(new MouseEvent("mousedown", { bubbles: true }));
    await settle();
    expect(q("[data-testid=secret-value]")).not.toBeNull();

    await click("[data-testid=secret-copy]");
    expect(writeText).toHaveBeenCalledWith(SECRET_KEY);

    const saved = q<HTMLInputElement>("[data-testid=secret-saved]")!;
    saved.checked = true;
    saved.dispatchEvent(new Event("change"));
    await settle();
    expect(close.disabled).toBe(false);
    await click("[data-testid=secret-close]");

    // 關閉後原文不在畫面、也不在瀏覽器儲存；清單只看到前綴、••• 與末四碼
    expect(document.body.innerHTML).not.toContain(SECRET_KEY);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(SECRET_KEY);
    expect(JSON.stringify({ ...window.localStorage })).not.toContain(SECRET_KEY);
    expect(q("[data-testid=key-k1]")?.textContent).toContain("erp_live_AbCdEfGhIjKl_•••WxYz");
  });

  it("key replay says it is shown only once", async () => {
    stubApi(prodBase({ [`POST ${API}/keys`]: { result: "k1", replayed: true, version: 3, csrf: "csrf-view", receipt: { version: 3 } } }));
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    await click("[data-testid=key-new]");
    typeInto(q("[data-testid=key-name]"), "官網");
    await submit("[data-testid=key-create-form]");
    expect(q("[data-testid=secret-value]")).toBeNull();
    expect(q("[data-testid=key-replayed]")?.textContent).toContain("金鑰只在第一次建立時顯示");
  });

  it("scope defaults", async () => {
    stubApi(prodBase());
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    await click("[data-testid=key-new]");
    const checked = (v: string) => q<HTMLInputElement>(`[data-testid="key-scope-${v}"]`)!.checked;
    for (const v of ["orders:write", "orders:read", "products:read", "inventory:read"]) expect(checked(v)).toBe(true);
    for (const v of ["logistics:cvs_map", "events:read"]) expect(checked(v)).toBe(false);
    // 名稱照後端
    expect(q("[data-testid=key-create-form]")?.textContent).toContain("超商選店（後端）");
  });

  it("key create error shown verbatim and revoke", async () => {
    const fetchMock = stubApi(
      prodBase({
        [`${API}/keys`]: { items: [keyRow({ last_used_at: "2026-11-18T08:30:00+08:00" })] },
        [`POST ${API}/keys`]: err(409, "channel_account_required", "請先建立一個官網通路帳號（後端）"),
        [`POST ${API}/keys/k1/revoke`]: { result: "k1", version: 4, csrf: "csrf-view", receipt: { version: 4 } },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    expect(q("[data-testid=key-k1]")?.textContent).toContain("2026-11-18 08:30");
    await click("[data-testid=key-new]");
    typeInto(q("[data-testid=key-name]"), "官網");
    await submit("[data-testid=key-create-form]");
    expect(q("[data-testid=key-create-error]")?.textContent).toBe("請先建立一個官網通路帳號（後端）");

    await click("[data-testid=key-create-cancel]");
    await click("[data-testid=key-revoke-k1]");
    await click("[data-testid=key-revoke-confirm-k1]");
    expect(callsTo(fetchMock, `${API}/keys/k1/revoke`)).toHaveLength(1);
  });

  it("webhook test event and deliveries", async () => {
    const fetchMock = stubApi(
      prodBase({
        [`${API}/webhooks`]: { items: [endpoint()] },
        [DELIVERIES_URL]: {
          items: [
            delivery({ id: 2, status: "failed", status_label: "送不到（後端）", last_status_code: 500, last_response_excerpt: "Internal Server Error", attempt: 9, delivered_at: null, can_redeliver: true }),
            // 卡住的等待中（背景工作停了）：後端說可以重送就有按鈕（不依狀態推論）
            delivery({ id: 3, status: "pending", status_label: "等待重試（後端）", attempt: 2, delivered_at: null, next_attempt_at: "2026-11-18T07:00:00+08:00", can_redeliver: true }),
            // 等待中、還沒卡住：沒有按鈕
            delivery({ id: 4, status: "pending", status_label: "等待重試（後端）", attempt: 1, delivered_at: null, next_attempt_at: "2026-11-18T10:00:00+08:00", can_redeliver: false }),
            delivery(),
          ],
          next_cursor: null,
        },
        [`POST ${API}/webhooks/w1/test`]: { result: "evt_1", version: 4, csrf: "csrf-view", receipt: { version: 4 } },
        [`POST ${API}/deliveries/2/redeliver`]: { result: "2", version: 5, csrf: "csrf-view", receipt: { version: 5 } },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");

    expect(q("[data-testid=webhook-w1]")?.textContent).toContain("訂單成立（後端）");
    await click("[data-testid=webhook-test-w1]");
    expect(callsTo(fetchMock, `${API}/webhooks/w1/test`)).toHaveLength(1);
    // 送出測試事件後重新讀取投遞紀錄
    expect(callsTo(fetchMock, DELIVERIES_URL, "GET").length).toBeGreaterThanOrEqual(2);

    const ok = q("[data-testid=delivery-1]")!;
    expect(ok.querySelector("[data-testid=delivery-code]")?.textContent).toBe("200");
    expect(ok.textContent).toContain("ok");
    expect(ok.querySelector("[data-testid=delivery-redeliver-1]")).toBeNull();

    const failed = q("[data-testid=delivery-2]")!;
    expect(failed.querySelector("[data-testid=delivery-code]")?.textContent).toBe("500");
    expect(failed.textContent).toContain("Internal Server Error");
    expect(failed.textContent).toContain("送不到（後端）");
    await click("[data-testid=delivery-redeliver-2]");
    expect(callsTo(fetchMock, `${API}/deliveries/2/redeliver`)).toHaveLength(1);
    expect(q("[data-testid=delivery-redeliver-3]")).not.toBeNull();
    expect(q("[data-testid=delivery-redeliver-4]")).toBeNull();
  });

  it("rejected actions reload the list and keep the message", async () => {
    let revoked = false;
    const fetchMock = stubApi(
      prodBase({
        [`${API}/keys`]: () => json(200, { items: [keyRow(revoked ? { revoked_at: "2026-11-18T10:00:00+08:00" } : {})] }),
        [`POST ${API}/keys/k1/revoke`]: () => {
          revoked = true;
          return err(409, "api_key_revoked", "這把金鑰已經撤銷（後端）")();
        },
        [`${API}/webhooks`]: { items: [endpoint()] },
        [`POST ${API}/webhooks/w1/disable`]: err(409, "webhook_endpoint_disabled", "這個端點已經停用（後端）"),
        [DELIVERIES_URL]: { items: [delivery({ id: 2, status: "failed", status_label: "送不到（後端）", can_redeliver: true })], next_cursor: null },
        [`POST ${API}/deliveries/2/redeliver`]: err(409, "webhook_endpoint_disabled", "這個端點已停用，請先重新啟用再重送（後端）"),
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    const keyReads = callsTo(fetchMock, `${API}/keys`, "GET").length;
    await click("[data-testid=key-revoke-k1]");
    await click("[data-testid=key-revoke-confirm-k1]");
    await vi.waitFor(() => expect(callsTo(fetchMock, `${API}/keys`, "GET").length).toBeGreaterThan(keyReads));
    await settle();
    expect(document.body.textContent).toContain("這把金鑰已經撤銷（後端）");

    const hookReads = callsTo(fetchMock, `${API}/webhooks`, "GET").length;
    await click("[data-testid=webhook-disable-w1]");
    await vi.waitFor(() => expect(callsTo(fetchMock, `${API}/webhooks`, "GET").length).toBeGreaterThan(hookReads));
    await settle();
    expect(q("[data-testid=webhook-error-w1]")?.textContent).toBe("這個端點已經停用（後端）");

    const deliveryReads = callsTo(fetchMock, DELIVERIES_URL, "GET").length;
    await click("[data-testid=delivery-redeliver-2]");
    await vi.waitFor(() => expect(callsTo(fetchMock, DELIVERIES_URL, "GET").length).toBeGreaterThan(deliveryReads));
    await settle();
    expect(q("[data-testid=delivery-2]")?.textContent).toContain("這個端點已停用，請先重新啟用再重送（後端）");
  });

  it("webhook secret once, rotate overlap and disabled reason", async () => {
    const WHSEC = "whsec_" + "a".repeat(43);
    const ROTATED = "whsec_" + "b".repeat(43);
    const fetchMock = stubApi(
      prodBase({
        [`${API}/webhooks`]: { items: [endpoint(), endpoint({ id: "w2", status: "disabled", status_label: "已停用（後端）", disabled_reason: "連續 3 天送不到", actions: { test: false, rotate_secret: false, disable: false, enable: true } })] },
        [`POST ${API}/webhooks`]: { result: "w3", reveal: { secret: WHSEC }, version: 4, csrf: "csrf-view", receipt: { version: 4 } },
        [`POST ${API}/webhooks/w1/rotate-secret`]: { result: "w1", reveal: { secret: ROTATED }, version: 5, csrf: "csrf-view", receipt: { version: 5 } },
        [`POST ${API}/webhooks/w2/enable`]: { result: "w2", version: 6, csrf: "csrf-view", receipt: { version: 6 } },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    // 狀態照後端的 status_label，原因照後端的 disabled_reason，前端不另寫「已停用」
    expect(q("[data-testid=webhook-w2]")?.textContent).toContain("狀態：已停用（後端）");
    expect(q("[data-testid=webhook-disabled-reason]")?.textContent).toBe("原因：連續 3 天送不到");

    await click("[data-testid=webhook-new]");
    typeInto(q("[data-testid=webhook-url]"), "https://shop.example.com/hook");
    const ev = q<HTMLInputElement>('[data-testid="webhook-event-order.accepted"]')!;
    ev.checked = true;
    ev.dispatchEvent(new Event("change"));
    await settle();
    await submit("[data-testid=webhook-create-form]");
    expect(bodyOf(callsTo(fetchMock, `${API}/webhooks`, "POST")[0])).toEqual({ url: "https://shop.example.com/hook", events: ["order.accepted"] });
    expect(q("[data-testid=secret-value]")?.textContent).toBe(WHSEC);
    const saved = q<HTMLInputElement>("[data-testid=secret-saved]")!;
    saved.checked = true;
    saved.dispatchEvent(new Event("change"));
    await settle();
    await click("[data-testid=secret-close]");
    expect(document.body.innerHTML).not.toContain(WHSEC);

    await click("[data-testid=webhook-rotate-w1]");
    // 輪換前的說明是後端的 rotation_note（重疊期改了也跟著變）
    expect(q("[data-testid=webhook-rotate-explain-w1]")?.textContent).toContain("新舊密鑰在 24 小時內都有效（後端）");
    await click("[data-testid=webhook-rotate-confirm-w1]");
    expect(q("[data-testid=secret-value]")?.textContent).toBe(ROTATED);

    // 重新啟用
    const saved2 = q<HTMLInputElement>("[data-testid=secret-saved]")!;
    saved2.checked = true;
    saved2.dispatchEvent(new Event("change"));
    await settle();
    await click("[data-testid=secret-close]");
    await click("[data-testid=webhook-enable-w2]");
    expect(callsTo(fetchMock, `${API}/webhooks/w2/enable`)).toHaveLength(1);
  });

  it("boss summary first advanced collapsed", async () => {
    stubApi(prodBase());
    const { wrapper } = await mountApp("/erp/developer");
    expect(q("[data-testid=dev-summary]")?.textContent).toContain("官網連線正常，最近 24 小時送來 35 張訂單，0 次通知失敗");
    expect(q("[data-testid=dev-docs-link]")?.getAttribute("href")).toContain("/developers");
    expect(q("[data-testid=dev-keys]")).toBeNull();
    expect(q("[data-testid=dev-webhooks]")).toBeNull();
    await click("[data-testid=dev-advanced-toggle]");
    expect(q("[data-testid=dev-keys]")).not.toBeNull();
    expect(wrapper.text()).toContain("進階");
  });

  it("summary with failures asks to hand advanced to the engineer", async () => {
    stubApi(prodBase({ [`${API}/summary`]: { ...SUMMARY, failures_24h: 3 } }));
    await mountApp("/erp/developer");
    expect(q("[data-testid=dev-summary]")?.textContent).toContain("有 3 次通知送不到官網，請把下面的『進階』交給官網工程師");
  });

  it("sandbox banner and nav in simulation", async () => {
    const SIM_HEALTH = { name: "erpcrm", version: "0.1.0", simulation: true, real_finance: false, currency: "SIM" };
    const fetchMock = stubApi({
      "/api/health": SIM_HEALTH,
      "/api/v1/workspace/view": { workspace: workspace(), csrf: "c", version: 7, report: null },
      [`${API}/options`]: OPTIONS,
      [`${API}/summary`]: SUMMARY,
      [`${API}/keys`]: { items: [] },
      [`${API}/webhooks`]: { items: [] },
      [DELIVERIES_URL]: { items: [], next_cursor: null },
    });
    const { router } = await mountApp("/sandbox/developer");
    expect(router.currentRoute.value.path).toBe("/sandbox/developer");
    const link = Array.from(document.querySelectorAll("nav a")).find((a) => a.textContent?.includes("開發者"));
    expect(link?.getAttribute("href")).toContain("/sandbox/developer");
    expect(q("[data-testid=sandbox-banner]")?.textContent).toContain("這是沙盒，資料會被清除。沙盒工作區閒置會被清除，金鑰也會一起失效");
    expect(callsTo(fetchMock, `${API}/summary`, "GET")).toHaveLength(1);

    // 正式模式的開發者頁沒有沙盒說明；模擬模式前往 /erp/developer 回到工作總覽
    await router.push("/erp/developer");
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");
  });

  it("sandbox simulate shipping uses the test key once", async () => {
    const SIM_HEALTH = { name: "erpcrm", version: "0.1.0", simulation: true, real_finance: false, currency: "SIM" };
    const SIM = "/api/open/v1/sandbox/orders/W1001/simulate";
    const fetchMock = stubApi({
      "/api/health": SIM_HEALTH,
      "/api/v1/workspace/view": { workspace: workspace(), csrf: "c", version: 7, report: null },
      [`${API}/options`]: OPTIONS,
      [`${API}/summary`]: SUMMARY,
      [`${API}/keys`]: { items: [] },
      [`${API}/webhooks`]: { items: [] },
      [DELIVERIES_URL]: { items: [], next_cursor: null },
      [`POST ${SIM}`]: { external_order_id: "W1001", status: "shipped", status_label: "已出貨（後端）", version: 2, shipments: [{ carrier: "tcat", tracking_number: "SBX0000000001", cvs_payment_no: null, status: "shipped", shipped_on: "2026-11-19" }], invoice: null },
      "POST /api/open/v1/sandbox/orders/W404/simulate": err(409, "sandbox_transition", "這張訂單目前是「已取消」，不能模擬出貨（後端）"),
    });
    await mountApp("/sandbox/developer");
    expect(q("[data-testid=sandbox-simulate]")).toBeNull();
    await click("[data-testid=dev-advanced-toggle]");
    expect(q("[data-testid=sandbox-simulate]")).not.toBeNull();
    typeInto(q("[data-testid=sandbox-simulate-key]"), "erp_test_abcdefghijklmnop");
    typeInto(q("[data-testid=sandbox-simulate-order]"), "W1001");
    await settle();
    await click("[data-testid=sandbox-simulate-ship]");
    await vi.waitFor(async () => {
      await settle();
      expect(q("[data-testid=sandbox-simulate-result]")).not.toBeNull();
    });
    const [call] = callsTo(fetchMock, SIM);
    const init = call[1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer erp_test_abcdefghijklmnop");
    expect(headers.get("Idempotency-Key")).toBeTruthy();
    expect(init.credentials).toBe("omit");
    expect(bodyOf(call)).toEqual({ event: "shipped" });
    expect(q("[data-testid=sandbox-simulate-result]")?.textContent).toContain("已出貨（後端）");
    expect(q("[data-testid=sandbox-simulate-result]")?.textContent).toContain("SBX0000000001");
    // 金鑰送出後就清空，不留在畫面上
    expect(q<HTMLInputElement>("[data-testid=sandbox-simulate-key]")?.value).toBe("");
    expect(document.body.textContent).not.toContain("erp_test_abcdefghijklmnop");

    typeInto(q("[data-testid=sandbox-simulate-key]"), "erp_test_abcdefghijklmnop");
    typeInto(q("[data-testid=sandbox-simulate-order]"), "W404");
    await settle();
    await click("[data-testid=sandbox-simulate-ship]");
    await vi.waitFor(async () => {
      await settle();
      expect(q("[data-testid=sandbox-simulate-error]")?.textContent).toBe("這張訂單目前是「已取消」，不能模擬出貨（後端）");
    });
  });

  it("production page has no sandbox banner", async () => {
    stubApi(prodBase());
    const { router } = await mountApp("/erp/developer");
    expect(router.currentRoute.value.path).toBe("/erp/developer");
    expect(document.body.textContent).not.toContain("這是沙盒");
    // 模擬出貨只在沙盒
    await click("[data-testid=dev-advanced-toggle]");
    expect(q("[data-testid=sandbox-simulate]")).toBeNull();
    expect(q("[data-testid=nav-group-channels]")?.textContent).toContain("通路");
    expect(q("[data-testid=nav-group-channels]")?.textContent).toContain("開發者");
    // 正式模式沒有 /sandbox/developer
    await router.push("/sandbox/developer");
    await settle();
    expect(router.currentRoute.value.path).toBe("/overview");
  });

  it("without developer:manage the page is not reachable", async () => {
    stubApi(prodBase({ "/api/v1/workspace/view": devView([]) }));
    const { router } = await mountApp("/erp/developer");
    expect(router.currentRoute.value.path).toBe("/overview");
    expect(q("[data-testid=nav-group-channels]")).toBeNull();
  });

  it("leaving the page with an unsaved secret asks first", async () => {
    stubApi(prodBase({ [`POST ${API}/keys`]: { result: "k1", reveal: { key: SECRET_KEY }, replayed: false, version: 3, csrf: "csrf-view", receipt: { version: 3 } } }));
    const confirm = vi.fn(() => false);
    vi.stubGlobal("confirm", confirm);
    const { router } = await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    await click("[data-testid=key-new]");
    typeInto(q("[data-testid=key-name]"), "官網");
    await submit("[data-testid=key-create-form]");
    expect(q("[data-testid=secret-value]")?.textContent).toBe(SECRET_KEY);

    // 不確定離開：留在這一頁，金鑰還在
    await router.push("/overview");
    await settle();
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(router.currentRoute.value.path).toBe("/erp/developer");
    expect(q("[data-testid=secret-value]")?.textContent).toBe(SECRET_KEY);

    // 勾了「我已妥善保存」之後換頁不再問
    const saved = q<HTMLInputElement>("[data-testid=secret-saved]")!;
    saved.checked = true;
    saved.dispatchEvent(new Event("change"));
    await settle();
    await router.push("/overview");
    await settle();
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(router.currentRoute.value.path).toBe("/overview");
  });

  it("advanced toggle double click stays open", async () => {
    let release = () => {};
    const gate = hold(new Promise<void>((r) => (release = r)));
    stubApi(
      prodBase({
        [`${API}/options`]: async () => {
          await gate;
          return new Response(JSON.stringify(OPTIONS), { status: 200 });
        },
      }),
    );
    await mountApp("/erp/developer");
    const toggle = q<HTMLButtonElement>("[data-testid=dev-advanced-toggle]")!;
    toggle.click();
    await settle();
    expect(toggle.disabled).toBe(true);
    toggle.click();
    release();
    await settle();
    expect(q("[data-testid=dev-keys]")).not.toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
  });

  it("deliveries reload drops a stale load-more page", async () => {
    let release = () => {};
    const gate = hold(new Promise<void>((r) => (release = r)));
    let reloaded = false;
    stubApi(
      prodBase({
        [DELIVERIES_URL]: () =>
          new Response(JSON.stringify(reloaded ? { items: [delivery({ id: 9 })], next_cursor: null } : { items: [delivery()], next_cursor: "c1" }), { status: 200 }),
        [`${DELIVERIES_URL}&cursor=c1`]: async () => {
          await gate;
          return new Response(JSON.stringify({ items: [delivery({ id: 5 })], next_cursor: "c2" }), { status: 200 });
        },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    q<HTMLButtonElement>("[data-testid=deliveries-more]")!.click();
    await settle();
    reloaded = true;
    await click("[data-testid=deliveries-reload]");
    release();
    await settle();
    // 重新整理後的清單不會被舊的「載入更多」接上第 5 筆
    expect(q("[data-testid=delivery-9]")).not.toBeNull();
    expect(q("[data-testid=delivery-5]")).toBeNull();
    expect(q("[data-testid=deliveries-more]")).toBeNull();
  });

  it("key create picks the website channel account", async () => {
    const fetchMock = stubApi(
      prodBase({
        [`${API}/options`]: { ...OPTIONS, channel_accounts: [{ id: "ca1", display_name: "官網 A" }, { id: "ca2", display_name: "官網 B" }] },
        [`${API}/keys`]: { items: [keyRow({ channel_account_id: "ca2" })] },
        [`POST ${API}/keys`]: { result: "k2", replayed: true, version: 3, csrf: "csrf-view", receipt: { version: 3 } },
      }),
    );
    await mountApp("/erp/developer");
    await click("[data-testid=dev-advanced-toggle]");
    expect(q("[data-testid=key-account]")?.textContent).toContain("官網 B");
    await click("[data-testid=key-new]");
    typeInto(q("[data-testid=key-name]"), "官網");
    await settle();
    // 不只一個官網：沒選不能送出
    expect(q<HTMLButtonElement>("[data-testid=key-create-submit]")!.disabled).toBe(true);
    const select = q<HTMLSelectElement>("[data-testid=key-account-select]")!;
    select.value = "ca2";
    select.dispatchEvent(new Event("change"));
    await settle();
    await submit("[data-testid=key-create-form]");
    expect(bodyOf(callsTo(fetchMock, `${API}/keys`, "POST")[0]).channel_account_id).toBe("ca2");
  });

  it("worker paused banner", async () => {
    stubApi(prodBase({}, { ...PROD_HEALTH, worker_ok: false }));
    await mountApp("/erp/developer");
    expect(document.body.textContent).toContain("背景同步暫停中，請聯絡系統管理員");
  });
});
