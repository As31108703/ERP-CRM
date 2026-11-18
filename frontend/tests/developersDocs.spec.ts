import { createHmac } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { callsTo, mountApp, PROD_HEALTH, resetClient, settle, stubApi } from "./authHarness";
import { json } from "./overviewHarness";
import { verifyErpSignature } from "../src/modules/developer/docs/examples/verify.js";
import "../src/modules/developer/docs/DevelopersDocsPage.vue";

beforeEach(resetClient);
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = "";
});

/** `GET /api/open/v1/errors`（R-25，Task 8）：錯誤代碼、狀態碼、標題與修正方式都來自後端。 */
const ERRORS = [
  { code: "order_conflict", status: 409, title: "同一個訂單編號送了不同內容（後端）", fix: "訂單成立後不能用重送改內容（後端）" },
  { code: "scope_missing", status: 403, title: "金鑰沒有這個權限（後端）", fix: "請在開發者頁建立含這個權限的金鑰（後端）" },
];

/** 最小的 OpenAPI 文件（Task 8 的 `/api/open/v1/openapi.json`）。 */
const OPENAPI = {
  openapi: "3.1.0",
  info: { title: "ERP 開放 API", version: "1" },
  paths: {
    "/orders": {
      post: { summary: "建立訂單（後端）", description: "external_order_id 是權威鍵（後端）", security: [{ ApiKey: ["orders:write"] }] },
    },
    "/orders/{external_order_id}": {
      get: { summary: "查詢訂單（後端）", security: [{ ApiKey: ["orders:read"] }] },
    },
  },
};

const DOCS_ROUTES = {
  "/api/open/v1/errors": ERRORS,
  "/api/open/v1/openapi.json": OPENAPI,
};

const DOCS_DIR = join(__dirname, "..", "src", "modules", "developer", "docs");

describe("developers docs", () => {
  it("public page without login", async () => {
    // 正式模式、未登入
    const fetchMock = stubApi({
      "/api/health": PROD_HEALTH,
      "/api/v1/auth/me": () => json(401, { error: { code: "auth_required", message: "請先登入" } }),
      ...DOCS_ROUTES,
    });
    // jsdom 沒有 scrollIntoView：只在這個測試裝上，結束時拿掉（不影響其他測試）
    const scroll = vi.fn();
    Object.defineProperty(Element.prototype, "scrollIntoView", { value: scroll, configurable: true, writable: true });
    onTestFinished(() => {
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    });
    const { router } = await mountApp("/developers?error=order_conflict");
    expect(router.currentRoute.value.path).toBe("/developers");
    const anchor = document.getElementById("error-order_conflict");
    expect(anchor).not.toBeNull();
    expect(anchor?.textContent).toContain("同一個訂單編號送了不同內容（後端）");
    expect(anchor?.textContent).toContain("409");
    expect(scroll).toHaveBeenCalled();
    // 端點來自 openapi.json
    expect(document.body.textContent).toContain("建立訂單（後端）");
    expect(document.body.textContent).toContain("POST /api/open/v1/orders");
    expect(document.body.textContent).toContain("orders:write");
    // 下載 openapi.json
    expect(document.querySelector("[data-testid=docs-openapi]")?.getAttribute("href")).toBe("/api/open/v1/openapi.json");
    // 範例照檔案原文顯示
    expect(document.querySelector("[data-testid=docs-example-php]")?.textContent).toContain("function verify_erp_signature");
    expect(document.querySelector("[data-testid=docs-example-python]")?.textContent).toContain("def verify_erp_signature");
    expect(document.querySelector("[data-testid=docs-example-node]")?.textContent).toContain("verifyErpSignature");
    expect(document.querySelector("[data-testid=docs-example-curl]")?.textContent).toContain("Idempotency-Key");
    // 文件頁不需要公司資料：沒有讀 view
    expect(callsTo(fetchMock, "/api/v1/workspace/view", "GET")).toHaveLength(0);
    expect(document.querySelector("[data-testid=login-form]")).toBeNull();
    // 頁面自己的請求只打公開的 /api/open/v1/*，而且不帶 cookie
    const docsCalls = fetchMock.mock.calls.filter((c) => String(c[0]).startsWith("/api/open/v1/"));
    expect(docsCalls.length).toBeGreaterThanOrEqual(2);
    for (const c of docsCalls) expect((c[1] as RequestInit | undefined)?.credentials).toBe("omit");
    // 除了模式判斷的 /api/health 沒有別的請求（不呼叫 /api/v1/auth/me，未登入的 401 不會把人導去登入）
    const others = fetchMock.mock.calls.map((c) => String(c[0])).filter((u) => !u.startsWith("/api/open/v1/"));
    expect(others.every((u) => u === "/api/health")).toBe(true);
    // 分頁標題是文件頁自己的，不是登入後的「{公司名}｜正式環境」
    expect(document.title).toBe("開放 API 串接文件");
  });

  it("public page in simulation without workspace", async () => {
    stubApi({
      "/api/health": { name: "erpcrm", version: "0.1.0", simulation: true, real_finance: false, currency: "SIM" },
      "/api/v1/workspace/view": { workspace: null, csrf: "c", version: 0, report: null },
      ...DOCS_ROUTES,
    });
    const { router } = await mountApp("/developers");
    expect(router.currentRoute.value.path).toBe("/developers");
    expect(document.getElementById("error-order_conflict")).not.toBeNull();
    expect(document.getElementById("error-scope_missing")?.textContent).toContain("請在開發者頁建立含這個權限的金鑰（後端）");
  });

  it("errors that cannot be loaded say so", async () => {
    stubApi({
      "/api/health": PROD_HEALTH,
      "/api/open/v1/errors": () => json(503, { error: { code: "unavailable", message: "暫時無法使用（後端）" } }),
    });
    await mountApp("/developers");
    await settle();
    expect(document.querySelector("[data-testid=docs-errors-failed]")?.textContent).toContain("暫時無法使用（後端）");
  });

  it("no external scripts or stylesheets", () => {
    const files = [join(DOCS_DIR, "DevelopersDocsPage.vue"), ...readdirSync(join(DOCS_DIR, "examples")).map((f) => join(DOCS_DIR, "examples", f))];
    const external = /<(script[^>]*\bsrc|link[^>]*\bhref)\s*=\s*["']?\s*(https?:)?\/\//i;
    for (const f of files) expect(external.test(readFileSync(f, "utf8")), f).toBe(false);
  });

  it("node verify example", () => {
    const secret = "whsec_test";
    const t = 1793679776;
    const body = '{"id":"evt_1"}';
    const v1 = createHmac("sha256", secret).update(`${t}.${body}`).digest("hex");
    const header = `t=${t},v1=${v1}`;
    expect(verifyErpSignature(header, secret, body, t)).toBe(true);
    // 本文改一個字元
    expect(verifyErpSignature(header, secret, '{"id":"evt_2"}', t)).toBe(false);
    // 超過 5 分鐘（前後都算）
    expect(verifyErpSignature(header, secret, body, t + 301)).toBe(false);
    expect(verifyErpSignature(header, secret, body, t - 301)).toBe(false);
    expect(verifyErpSignature(header, secret, body, t + 300)).toBe(true);
    // 輪換期間兩個 v1：第一個錯、第二個對
    const wrong = createHmac("sha256", "whsec_old").update(`${t}.${body}`).digest("hex");
    expect(verifyErpSignature(`t=${t},v1=${wrong},v1=${v1}`, secret, body, t)).toBe(true);
    // 錯的密鑰、壞掉的標頭
    expect(verifyErpSignature(header, "whsec_other", body, t)).toBe(false);
    expect(verifyErpSignature("v1=" + v1, secret, body, t)).toBe(false);
    expect(verifyErpSignature(`t=${t}`, secret, body, t)).toBe(false);
    expect(verifyErpSignature(`t=${t},v1=zz`, secret, body, t)).toBe(false);
    // 多位元組字元以 UTF-8 計算
    const zh = '{"name":"王小明"}';
    const zv = createHmac("sha256", secret).update(`${t}.${zh}`, "utf8").digest("hex");
    expect(verifyErpSignature(`t=${t},v1=${zv}`, secret, zh, t)).toBe(true);
  });
});
