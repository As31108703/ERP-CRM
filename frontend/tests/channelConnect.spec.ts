import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bodyOf, callsTo, header, mountApp, PROD_HEALTH, resetClient, session, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";
import "../src/modules/channels/production/ConnectWizard.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  document.body.innerHTML = "";
});

const API = "/api/v1/channels";
type Obj = Record<string, unknown>;

const MODULES = ["crm", "inventory", "purchasing", "sales", "channels", "einvoice"];
function view(extra: string[] = []) {
  const v = roleView("owner", C1, "csrf-view", MODULES);
  return { ...v, permissions: [...v.permissions, "channels:read", "channels:write", "channels:manage", ...extra] };
}
const receipt = (result: string) => ({ result, replayed: false, version: 5, csrf: "csrf-view", receipt: { version: 5 } });

/** `GET /api/v1/channels/platforms`（R-25）：名稱、能力、報表與憑證欄位都來自後端。 */
const PLATFORMS = [
  { kind: "shopee", kind_label: "蝦皮（後端）", platform_name: "蝦皮", capabilities: ["file_orders", "file_settlement"], connections: [{ value: "file", label: "上傳報表（後端）" }], shop_id_required: true, file_kinds: [{ kind: "orders", label: "蝦皮訂單報表（後端）" }], credential_fields: null },
  { kind: "momo_supplier", kind_label: "momo 購物網供應商（後端）", platform_name: "momo", capabilities: ["file_orders", "file_settlement"], connections: [{ value: "file", label: "上傳報表（後端）" }], shop_id_required: true, file_kinds: [{ kind: "orders", label: "momo 購物網供應商訂單報表" }], credential_fields: [{ key: "vendor_code", label: "供應商編號" }, { key: "password", label: "主帳號密碼" }, { key: "otp_last3", label: "OTP 序號末三碼" }] },
  { kind: "pchome_24h", kind_label: "PChome 24h（後端）", platform_name: "PChome", capabilities: ["file_orders", "file_settlement"], connections: [{ value: "file", label: "上傳報表（後端）" }], shop_id_required: true, file_kinds: [{ kind: "orders", label: "PChome 24h 廠商訂單報表" }], credential_fields: [{ key: "vendor_id", label: "Vendor ID" }, { key: "encrypt_key", label: "Encrypt Key" }, { key: "encrypt_iv", label: "Encrypt IV" }] },
  { kind: "website", kind_label: "自家官網（後端）", platform_name: "自家官網", capabilities: ["open_api"], connections: [], shop_id_required: false, file_kinds: [], credential_fields: null },
];

function account(kind: string, over: Obj = {}): Obj {
  const p = PLATFORMS.find((x) => x.kind === kind)!;
  return {
    channel_account_id: "ca9",
    kind,
    kind_label: p.kind_label,
    platform_name: p.platform_name,
    display_name: "新賣場",
    external_shop_id: "S9",
    connection: "file",
    connection_label: "上傳報表（後端）",
    status: "active",
    capabilities: p.capabilities,
    file_kinds: p.file_kinds,
    credential: p.credential_fields ? { configured: false, last4: null } : null,
    last_synced_at: null,
    last_import_at: null,
    attention_count: 0,
    row_version: 0,
    ...over,
  };
}

function base(kind: string, over: Obj = {}): Obj {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": view(),
    [`${API}/platforms`]: PLATFORMS,
    [`${API}/environment`]: { egress_ip: "203.0.113.10", callback_base_url: null, push_reachable: false },
    [`${API}/accounts`]: { items: [account(kind)] },
    "POST /api/v1/sales/channel-accounts": receipt("ca9"),
    "/api/v1/einvoice/channel-modes": { items: [] },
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
const typeInto = (sel: string, value: string) => {
  const input = q<HTMLInputElement>(sel)!;
  input.value = value;
  input.dispatchEvent(new Event("input"));
};
async function submit(sel: string): Promise<void> {
  q<HTMLFormElement>(sel)!.dispatchEvent(new Event("submit", { cancelable: true }));
  await settle();
}
async function createShop(): Promise<void> {
  typeInto("[data-testid=wizard-shop-name]", "新賣場");
  typeInto("[data-testid=wizard-shop-id]", "S9");
  await submit("[data-testid=wizard-shop-form]");
}

describe("channel connect wizard", () => {
  it("shopee only file upload and two reports", async () => {
    const fetchMock = stubApi(base("shopee"));
    await mountApp("/erp/channels/connect");
    expect(q("[data-testid=wizard-platform]")?.textContent).toContain("蝦皮（後端）");
    await click("[data-testid=wizard-kind-shopee]");
    expect(q("[data-testid=wizard-shop-id-label]")?.textContent).toBe("平台的賣場編號 *");
    await createShop();
    expect(bodyOf(callsTo(fetchMock, "/api/v1/sales/channel-accounts")[0])).toEqual({ kind: "shopee", display_name: "新賣場", external_shop_id: "S9" });

    // 連線方式只有「上傳報表」（後端能力沒有 api_orders）
    expect(q("[data-testid=wizard-connection-file]")).not.toBeNull();
    expect(q("[data-testid=wizard-connection-api]")).toBeNull();
    expect(q("[data-testid=wizard-only-choice]")?.textContent).toBe("蝦皮目前只能用「上傳報表（後端）」的方式連線。");
    // 要下載哪兩種報表、在哪裡下載
    const reports = document.querySelectorAll("[data-testid=wizard-report]");
    expect(reports).toHaveLength(2);
    expect(reports[0].textContent).toContain("訂單報表");
    expect(reports[0].textContent).toContain("賣家中心");
    expect(reports[1].textContent).toContain("撥款報表");
    expect(q("[data-testid=wizard-reports]")?.textContent).toContain("蝦皮訂單報表（後端）");
    expect(q("[data-testid=wizard-credentials]")).toBeNull();

    // 沒有改連線方式就不送 PATCH；公司有電子發票但這個通路沒有模式時可以跳過
    await click("[data-testid=wizard-connection-next]");
    expect(fetchMock.mock.calls.some((c) => (c[1] as RequestInit | undefined)?.method === "PATCH")).toBe(false);
    await click("[data-testid=wizard-invoice-skip]");
    expect(q("[data-testid=wizard-done]")?.textContent).toContain("已接上 新賣場");
  });

  it("momo prerequisites show egress ip", async () => {
    stubApi(base("momo_supplier"));
    // 網址帶平台時直接從賣場資料開始
    await mountApp("/erp/channels/connect/momo_supplier");
    expect(q("[data-testid=wizard-shop]")?.textContent).toContain("momo 購物網供應商（後端）");
    await createShop();
    expect(q("[data-testid=wizard-prereq]")?.textContent).toContain("請先在 momo 後台 H1112 登記這個 IP：203.0.113.10");
    // 每個憑證欄位的名稱照後端，另附「去哪裡找」
    expect(q("[data-testid=wizard-credentials]")?.textContent).toContain("OTP 序號末三碼");
    expect(q("[data-testid=wizard-credentials]")?.textContent).toContain("去哪裡找");
    expect(q("[data-testid=wizard-cred-status]")?.textContent).toContain("尚未設定");
  });

  it("momo prerequisites without egress ip", async () => {
    stubApi(base("momo_supplier", { [`${API}/environment`]: { egress_ip: null, callback_base_url: null, push_reachable: false } }));
    await mountApp("/erp/channels/connect/momo_supplier");
    await createShop();
    expect(q("[data-testid=wizard-prereq]")?.textContent).toContain("請先在 momo 後台 H1112 登記這個 IP：部署時會提供固定 IP");
  });

  it("credentials masked after save", async () => {
    let saved = false;
    const KEY = "k".repeat(28) + "9912";
    const fetchMock = stubApi(
      base("pchome_24h", {
        [`${API}/accounts`]: () => json(200, { items: [account("pchome_24h", saved ? { credential: { configured: true, last4: "9912" } } : {})] }),
        [`PUT ${API}/accounts/ca9/credentials`]: () => {
          saved = true;
          return json(200, receipt("ca9"));
        },
      }),
    );
    await mountApp("/erp/channels/connect/pchome_24h");
    await createShop();
    expect(q("[data-testid=wizard-prereq]")?.textContent).toContain("203.0.113.10");
    // 三個欄位都是密碼欄
    for (const k of ["vendor_id", "encrypt_key", "encrypt_iv"]) expect(q<HTMLInputElement>(`[data-testid=wizard-cred-${k}]`)?.type).toBe("password");
    typeInto("[data-testid=wizard-cred-vendor_id]", "V001");
    typeInto("[data-testid=wizard-cred-encrypt_key]", KEY);
    // 值照輸入原樣送出（頭尾的空白也是密鑰的一部分）
    typeInto("[data-testid=wizard-cred-encrypt_iv]", " iv-secret-0000 ");
    await submit("[data-testid=wizard-cred-form]");

    const [put] = callsTo(fetchMock, `${API}/accounts/ca9/credentials`, "PUT");
    expect(bodyOf(put)).toEqual({ values: { vendor_id: "V001", encrypt_key: KEY, encrypt_iv: " iv-secret-0000 " } });
    for (const k of ["vendor_id", "encrypt_key", "encrypt_iv"]) expect(q<HTMLInputElement>(`[data-testid=wizard-cred-${k}]`)?.value).toBe("");
    expect(q("[data-testid=wizard-cred-status]")?.textContent).toContain("已設定（末四碼 9912）");
    // 值不在畫面，也不存成未確認的操作
    expect(document.body.innerHTML).not.toContain(KEY);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(KEY);
  });

  it("credential save with unknown outcome asks to type again", async () => {
    const KEY = "k".repeat(28) + "5555";
    const fetchMock = stubApi(
      base("pchome_24h", {
        [`PUT ${API}/accounts/ca9/credentials`]: () => json(502, { error: { code: "bad_gateway", message: "伺服器暫時沒有回應（後端）" } }),
      }),
    );
    await mountApp("/erp/channels/connect/pchome_24h");
    await createShop();
    typeInto("[data-testid=wizard-cred-vendor_id]", "V001");
    typeInto("[data-testid=wizard-cred-encrypt_key]", KEY);
    typeInto("[data-testid=wizard-cred-encrypt_iv]", "iv");
    await submit("[data-testid=wizard-cred-form]");
    expect(callsTo(fetchMock, `${API}/accounts/ca9/credentials`, "PUT")).toHaveLength(1);
    expect(q("[data-testid=wizard-cred-retype]")?.textContent).toContain("請重新輸入每一欄");
    for (const k of ["vendor_id", "encrypt_key", "encrypt_iv"]) expect(q<HTMLInputElement>(`[data-testid=wizard-cred-${k}]`)?.value).toBe("");
    expect(q("[data-testid=wizard-cred-status]")?.textContent).toContain("尚未設定");
    expect(document.body.innerHTML).not.toContain(KEY);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(KEY);
  });

  it("website shop id is optional", async () => {
    stubApi(base("website"));
    await mountApp("/erp/channels/connect/website");
    expect(q("[data-testid=wizard-shop-id-label]")?.textContent).toBe("平台的賣場編號（可以不填）");
  });

  it("developer link needs the developer module as well as the permission", async () => {
    for (const modules of [[...MODULES, "developer"], MODULES]) {
      resetClient();
      stubApi(base("website", { "/api/v1/workspace/view": { ...view(["developer:manage"]), modules } }));
      await mountApp("/erp/channels/connect/website");
      typeInto("[data-testid=wizard-shop-name]", "官網");
      await submit("[data-testid=wizard-shop-form]");
      await vi.waitFor(() => expect(q("[data-testid=wizard-no-choice]")).not.toBeNull());
      const link = q("[data-testid=wizard-no-choice] a");
      if (modules.includes("developer")) expect(link?.getAttribute("href")).toContain("/erp/developer");
      else expect(link).toBeNull();
      document.body.innerHTML = "";
    }
  });

  it("invoice step posts channel mode", async () => {
    const fetchMock = stubApi(
      base("shopee", {
        "/api/v1/workspace/view": view(["einvoice:read", "einvoice:manage"]),
        "/api/v1/einvoice/channel-modes": {
          items: [
            {
              channel_account_id: "ca9",
              name: "新賣場",
              kind: "shopee",
              kind_label: "蝦皮（後端）",
              mode: "seller_issue",
              mode_label: "我自己開（後端）",
              responsibility: "seller",
              responsibility_label: "由你開立（後端）",
              issuer_label: null,
              upcoming: null,
              options: [
                { mode: "seller_issue", label: "我自己開（後端）" },
                { mode: "platform_collect", label: "蝦皮代收轉付（後端）" },
              ],
              history: [],
              actions: { update: true },
            },
          ],
        },
        "POST /api/v1/einvoice/channel-modes": receipt("ca9"),
      }),
    );
    await mountApp("/erp/channels/connect/shopee");
    await createShop();
    await click("[data-testid=wizard-connection-next]");
    expect(q("[data-testid=wizard-invoice]")?.textContent).toContain("我自己開（後端）");
    const radio = q<HTMLInputElement>("[data-testid=wizard-mode-platform_collect]")!;
    radio.checked = true;
    radio.dispatchEvent(new Event("change"));
    await settle();
    await click("[data-testid=wizard-invoice-save]");
    const [post] = callsTo(fetchMock, "/api/v1/einvoice/channel-modes");
    expect(bodyOf(post)).toEqual({ channel_account_id: "ca9", invoice_mode: "platform_collect" });
    expect(q("[data-testid=wizard-done]")).not.toBeNull();
  });

  it("api connection sends patch with connection version", async () => {
    const platforms = PLATFORMS.map((p) => (p.kind === "momo_supplier" ? { ...p, capabilities: [...p.capabilities, "api_orders"], connections: [...p.connections, { value: "api", label: "API 自動抓單（後端）" }] } : p));
    const fetchMock = stubApi(
      base("momo_supplier", {
        [`${API}/platforms`]: platforms,
        [`${API}/accounts`]: { items: [account("momo_supplier", { capabilities: ["api_orders", "file_orders"] })] },
        [`PATCH ${API}/accounts/ca9/connection`]: receipt("ca9"),
      }),
    );
    await mountApp("/erp/channels/connect/momo_supplier");
    await createShop();
    const api = q<HTMLInputElement>("[data-testid=wizard-connection-api]")!;
    api.checked = true;
    api.dispatchEvent(new Event("change"));
    await settle();
    await click("[data-testid=wizard-connection-next]");
    const [patch] = callsTo(fetchMock, `${API}/accounts/ca9/connection`, "PATCH");
    expect(bodyOf(patch)).toEqual({ connection: "api" });
    // 還沒有連線附表時版本是 0
    expect(header(patch, "If-Match-Record")).toBe("0");
  });

  it("wizard needs channels:manage", async () => {
    stubApi(base("shopee", { "/api/v1/workspace/view": roleView("sales", C1, "csrf-view", MODULES) }));
    const { router } = await mountApp("/erp/channels/connect");
    expect(router.currentRoute.value.path).toBe("/overview");
  });
});
