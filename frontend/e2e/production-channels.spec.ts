import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import {
  apiGet,
  channelFixture,
  channelOrders,
  channelStubProblem,
  createChannelAccount,
  createCompany,
  expectStubEvent,
  inviteAndSignup,
  invoicesOf,
  logisticsNotify,
  LOGISTICS_STUB_KEYS,
  openApi,
  ProdApi,
  registerVerified,
  shipOrder,
  stubHookPath,
  uniqueName,
  websiteOrderBody,
  websiteStubSecret,
  WEBSITE_STUB_URL,
  type Account,
} from "./production";

/**
 * 通路、物流與開放 API 情境（子專案 5 Task 18）：連接蝦皮並匯入報表、待處理與重新比對、同檔重傳；
 * 開發者頁建立正式金鑰與 webhook、官網以開放 API 建單；綠界超商批次寄件、列印與貨態通知；新竹單號檔
 * 與手機刷單號；會計上傳蝦皮撥款檔；平台 API 憑證只顯示末四碼；momo 商店 E106 由 momo 開立發票。
 *
 * 只對專用的 e2e 環境執行（全新的資料庫、正式模式加 worker、它自己的 Mailpit，見 README「測試」），
 * 絕對不要指向你平常使用的 docker compose 環境（18080、18081、8025 那一套）：
 * - 官網替身與綠界物流替身在主機上啟動，或以獨立的 `docker-compose.channels-e2e.yaml`（自己的 compose
 *   project，只有兩個替身）啟動；e2e 的後端與 worker 設 `INTEGRATIONS__WEBHOOK_STUB_HOST` 與
 *   `INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE` 指到替身；
 * - `E2E_WEBSITE_STUB_URL`、`E2E_ECPAY_LOGISTICS_STUB_URL` 沒有預設值、只能是本機，沒設時整個檔案略過；
 * - 建立公司後、寫入其他資料前，先確認後端的 `GET /api/v1/channels/environment` 回 `logistics_stub: true`（綠界物流連的是替身，裁定 R-27）。
 * - 正式模式的 webhook 只有在後端設了 `INTEGRATIONS__WEBHOOK_STUB_HOST` 時才送得到本機的官網替身，而這個
 *   設定在正式模式要搭配只限自架版的 `APP__WEBHOOK_ALLOW_PRIVATE`（裁定 T2-stubhost）；這份情境以雲端版
 *   註冊帳號，所以 `webhook_stub` 是 false 時，「官網替身收到 webhook」的檢查標成略過（附註原因），
 *   其他步驟照常執行。webhook 簽章與投遞另由沙盒情境（`sandbox-open-api.spec.ts`）與後端測試
 *   （`test_website_stub.py`）涵蓋。
 *
 * 七個步驟依序共用同一家零售公司（每次執行都用新的 email、公司名稱與統一編號）。帳號、公司、商品與
 * 庫存走 API，情境要看的操作走介面。
 */

interface Actor {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  account: Account;
}

interface World {
  baseURL: string;
  owner: Actor;
  company: string;
  shopee: string;
  website: string;
  liveKey: string;
  hookPath: string;
  webhookStub: boolean;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 300_000 });
test.skip(channelStubProblem() !== null, channelStubProblem() ?? "");

async function actor(browser: Browser, baseURL: string, tag: string, name: string): Promise<Actor> {
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", acceptDownloads: true });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, tag, name);
  await api.login(account);
  return { context, page, api, account };
}

async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

async function createItem(code: string): Promise<string> {
  return (await w.owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { code, name: `商品 ${code}`, sale_price_minor: 15000 }, { company: w.company })).result;
}

/** 平台訂單（以平台訂單編號）；等背景寫入。 */
async function channelOrder(externalOrderId: string): Promise<Awaited<ReturnType<typeof channelOrders>>[number]> {
  let row: Awaited<ReturnType<typeof channelOrders>>[number] | undefined;
  await expect
    .poll(async () => {
      row = (await channelOrders(w.owner.api, w.company, externalOrderId)).find((o) => o.external_order_id === externalOrderId);
      return Boolean(row);
    }, { timeout: 60_000 })
    .toBe(true);
  return row!;
}

/** 在通路頁上傳報表，等預檢出現（只有一個同平台的帳號時自動對到賣場）。 */
async function uploadReport(page: Page, file: ReturnType<typeof channelFixture>): Promise<void> {
  await open(page, "/erp/channels", "page-channels");
  await page.getByTestId("upload-input").setInputFiles(file);
  await expect(page.getByTestId("preview-headline")).toBeVisible({ timeout: 30_000 });
}

async function confirmImport(page: Page): Promise<void> {
  await page.getByTestId("preview-confirm").click();
  await expect(page.getByTestId("preview-result")).toBeVisible({ timeout: 90_000 });
}

test.beforeAll(async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "chn-owner", "林老闆");
  const company = await createCompany(owner.api, uniqueName("好日子選物"));
  // 先確認後端連的是測試替身，再寫入任何業務資料（裁定 R-27）
  const env = await apiGet<{ logistics_stub?: boolean; webhook_stub?: boolean }>(owner.api, "/api/v1/channels/environment", company);
  expect(env.logistics_stub, "後端沒有設定 INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE（綠界物流測試替身）").toBe(true);
  w = { baseURL, owner, company, shopee: "", website: "", liveKey: "", hookPath: "", webhookStub: env.webhook_stub === true };
  // A001、A002 有庫存；A003 故意先不建立（蝦皮報表裡用到它的兩張訂單會是待處理）
  const a001 = await createItem("A001");
  const a002 = await createItem("A002");
  const houses = await apiGet<{ items: { id: string; name: string }[] }>(owner.api, "/api/v1/inventory/warehouses", company);
  const main = houses.items.find((h) => h.name === "總倉")!.id;
  const opening = await owner.api.ok<{ result: string }>(
    "POST",
    "/api/v1/inventory/openings",
    { lines: [a001, a002].map((item_id) => ({ item_id, warehouse_id: main, qty: "200", unit_cost_minor: 6000 })) },
    { company },
  );
  const ob = await apiGet<{ row_version: number }>(owner.api, `/api/v1/inventory/openings/${opening.result}`, company);
  await owner.api.ok("POST", `/api/v1/inventory/openings/${opening.result}/post`, {}, { company, recordVersion: ob.row_version });
});

test.afterAll(async () => {
  await w?.owner.context.close();
});

test("channels › shopee import twice", async () => {
  const page = w.owner.page;
  // 連線精靈：蝦皮只有「上傳報表」一種方式
  await open(page, "/erp/channels/connect", "page-channel-connect");
  await page.getByTestId("wizard-kind-shopee").click();
  await page.getByTestId("wizard-shop-name").fill("蝦皮旗艦店");
  // 賣場編號全系統唯一（同一個賣場不能掛在兩家公司），每次執行用新的；公司只有一個蝦皮賣場時報表自動對到它
  await page.getByTestId("wizard-shop-id").fill(uniqueName("shopee").replace(/[^A-Za-z0-9]/g, ""));
  await page.getByTestId("wizard-shop-save").click();
  await expect(page.getByTestId("wizard-connection")).toBeVisible();
  await expect(page.getByTestId("wizard-only-choice")).toBeVisible();
  await page.getByTestId("wizard-connection-next").click();
  await expect(page.getByTestId("wizard-invoice")).toBeVisible();
  // 等發票模式讀完（讀取中時只有「下一步」）；可以設定時照預設儲存
  await expect(page.getByTestId("wizard-invoice").getByText("讀取中…")).toHaveCount(0);
  const save = page.getByTestId("wizard-invoice-save");
  await (await save.isVisible() ? save : page.getByTestId("wizard-invoice-skip")).click();
  await expect(page.getByTestId("wizard-done")).toBeVisible();
  const accounts = await apiGet<{ items: { channel_account_id: string; kind: string }[] }>(w.owner.api, "/api/v1/channels/accounts", w.company);
  w.shopee = accounts.items.find((a) => a.kind === "shopee")!.channel_account_id;

  // 拖進蝦皮訂單報表：自動辨識平台與賣場，預檢說 3 筆需要處理（A003 不存在 2 張、沒填貨號 1 張）
  await uploadReport(page, channelFixture("shopee_orders_big5.csv"));
  await expect(page.getByTestId("preview-headline")).toContainText("蝦皮訂單報表");
  await expect(page.getByTestId("preview-sentence")).toContainText("3 筆需要你處理");
  await confirmImport(page);
  const all = await channelOrders(w.owner.api, w.company);
  expect(all).toHaveLength(5);
  const accepted = all.find((o) => o.external_order_id === "2411010001AAAA")!;
  expect(accepted.sales_order).not.toBeNull();
  await open(page, `/erp/channels/orders/${accepted.id}`, "page-channel-order");
  await expect(page.getByTestId("order-sales-link")).toContainText(accepted.sales_order!.doc_no);

  // 待處理：照說明先建立商品編號 A003，再按「重新比對」
  const unknown = all.find((o) => o.external_order_id === "2411010003CCCC")!;
  expect(unknown.attention).toBe("sku_unknown");
  await open(page, "/erp/channels?tab=attention", "page-channels");
  await expect(page.getByTestId("attention-list")).toContainText("A003");
  await expect(page.getByTestId("attention-list")).toContainText("沒有填貨號");
  await createItem("A003");
  await open(page, `/erp/channels/orders/${unknown.id}`, "page-channel-order");
  await expect(page.getByTestId("order-attention")).toContainText("A003");
  await page.getByTestId("attention-rematch").click();
  await expect(page.getByTestId("order-sales-link")).toBeVisible({ timeout: 30_000 });
  await expect(page.getByTestId("order-attention")).toHaveCount(0);

  // 同一份檔案再上傳：提示匯入過，確認後訂單數不變
  await uploadReport(page, channelFixture("shopee_orders_big5.csv"));
  await expect(page.getByTestId("preview-previous")).toContainText("匯入過");
  await confirmImport(page);
  expect(await channelOrders(w.owner.api, w.company)).toHaveLength(5);
});

test("channels › open api live key and webhook", async ({ request }) => {
  const page = w.owner.page;
  w.website = await createChannelAccount(w.owner.api, w.company, "website", "好日子官網");
  await open(page, "/erp/developer", "page-developer");
  await page.getByTestId("dev-advanced-toggle").click();

  // 正式金鑰（erp_live_，只顯示一次）
  await page.getByTestId("key-new").click();
  await page.getByTestId("key-name").fill("官網");
  await expect(page.getByTestId("key-scope-orders:write")).toBeChecked();
  await page.getByTestId("key-create-submit").click();
  await expect(page.getByTestId("secret-dialog")).toBeVisible();
  w.liveKey = (await page.getByTestId("secret-value").innerText()).trim();
  expect(w.liveKey).toMatch(/^erp_live_/);
  await page.getByTestId("secret-saved").check();
  await page.getByTestId("secret-close").click();
  await expect(page.getByTestId("secret-dialog")).toHaveCount(0);

  // webhook：外部網址一定要 https（http 被拒）；改用替身允許的本機網址
  await page.getByTestId("webhook-new").click();
  await page.getByTestId("webhook-url").fill("http://shop.example.com/erp-webhook");
  for (const e of ["order.accepted", "order.shipped", "order.delivered"]) await page.getByTestId(`webhook-event-${e}`).check();
  await page.getByTestId("webhook-create-submit").click();
  await expect(page.getByTestId("webhook-create-error")).toBeVisible();
  if (!w.webhookStub) {
    test.info().annotations.push({ type: "skip", description: "後端沒有設定 INTEGRATIONS__WEBHOOK_STUB_HOST（正式模式只限自架版，裁定 T2-stubhost）：不驗官網替身收到的 webhook" });
    const res = await openApi(request, w.baseURL, w.liveKey, "POST", "/orders", websiteOrderBody(uniqueName("W").replace(/[^A-Za-z0-9-]/g, ""), "A001", "seller_home"));
    expect(res.status(), await res.text()).toBe(201);
    return;
  }
  w.hookPath = stubHookPath("live");
  await page.getByTestId("webhook-url").fill(`${WEBSITE_STUB_URL}${w.hookPath}`);
  await page.getByTestId("webhook-create-submit").click();
  await expect(page.getByTestId("secret-dialog")).toBeVisible();
  const secret = (await page.getByTestId("secret-value").innerText()).trim();
  expect(secret).toMatch(/^whsec_/);
  await websiteStubSecret(request, w.hookPath, secret);
  await page.getByTestId("secret-saved").check();
  await page.getByTestId("secret-close").click();

  // 官網以開放 API 建單 → 替身收到驗過簽章的 order.accepted
  const id = uniqueName("W").replace(/[^A-Za-z0-9-]/g, "");
  const res = await openApi(request, w.baseURL, w.liveKey, "POST", "/orders", websiteOrderBody(id, "A001", "seller_home"));
  expect(res.status(), await res.text()).toBe(201);
  const accepted = await expectStubEvent(request, w.hookPath, "order.accepted", (e) => e.data?.order?.external_order_id === id);
  expect(accepted.data?.order?.status).toBe("awaiting_shipment");
});

test("channels › cvs batch and status push", async ({ request }) => {
  const page = w.owner.page;
  // 綠界物流帳號（替身的自編金鑰；精靈只顯示末四碼）
  await open(page, "/erp/logistics/accounts/new", "page-logistics-wizard");
  await page.getByTestId("lwiz-provider-ecpay").click();
  await page.getByTestId("lwiz-name").fill("綠界超商");
  await page.getByTestId("lwiz-env-test").check();
  await page.getByTestId("lwiz-service-cvs_c2c").check();
  await page.getByTestId("lwiz-sender-name").fill("林老闆");
  await page.getByTestId("lwiz-sender-phone").fill("0912345678");
  await page.getByTestId("lwiz-create").click();
  await expect(page.getByTestId("lwiz-credentials")).toBeVisible();
  for (const [field, value] of Object.entries(LOGISTICS_STUB_KEYS)) await page.getByTestId(`lwiz-cred-${field}`).fill(value);
  await page.getByTestId("lwiz-cred-save").click();
  await expect(page.getByTestId("lwiz-cred-status")).toContainText("已設定");
  await expect(page.getByTestId("page-logistics-wizard")).not.toContainText(LOGISTICS_STUB_KEYS.hash_iv);
  await page.getByTestId("lwiz-cred-next").click();
  await expect(page.getByTestId("lwiz-done")).toBeVisible();

  // 官網送進 3 張 7-ELEVEN 取貨的訂單
  const ids = [1, 2, 3].map((n) => `${uniqueName("CVS").replace(/[^A-Za-z0-9-]/g, "")}-${n}`);
  for (const id of ids) {
    const res = await openApi(request, w.baseURL, w.liveKey, "POST", "/orders", websiteOrderBody(id, "A001", "seller_cvs"));
    expect(res.status(), await res.text()).toBe(201);
  }
  const rows = await Promise.all(ids.map((id) => channelOrder(id)));

  // 出貨頁勾這 3 張 → 建立寄件單 → 等建立完成 → 列印
  await open(page, "/erp/logistics/shipping", "page-shipping");
  await page.getByTestId("shipping-tab-cvs").click();
  for (const r of rows) await page.getByTestId(`cvs-pick-${r.id}`).check();
  await page.getByTestId("cvs-create-open").click();
  const service = page.getByTestId("cvs-service");
  if ((await service.inputValue()) === "") await service.selectOption("cvs_c2c");
  await page.getByTestId("cvs-create-submit").click();
  await expect(page.getByTestId("cvs-progress")).toContainText("建立進度：3／3", { timeout: 90_000 });
  const popup = page.waitForEvent("popup");
  await page.getByTestId("cvs-print").getByRole("button").first().click();
  // 分頁有開出來、沒有錯誤訊息；物流商的標籤放在沒有任何權限的 sandbox iframe 裡
  const label = await popup;
  await expect(label.locator("iframe[sandbox='']")).toHaveCount(1, { timeout: 30_000 });
  await expect(page.getByTestId("cvs-print-error")).toHaveCount(0);
  await label.close();

  // 替身送「已取貨」（2067）：訂單時間軸出現已送達，官網收到 order.shipped 與 order.delivered
  await logisticsNotify(request, "2067");
  let delivered = "";
  await expect
    .poll(async () => {
      for (const r of rows) {
        const detail = await apiGet<{ timeline: { text: string }[] }>(w.owner.api, `/api/v1/channels/orders/${r.id}`, w.company);
        if (detail.timeline.some((t) => t.text.includes("已送達"))) delivered = r.id;
      }
      return delivered;
    }, { timeout: 60_000 })
    .not.toBe("");
  await open(page, `/erp/channels/orders/${delivered}`, "page-channel-order");
  await expect(page.getByTestId("order-timeline")).toContainText("已送達");
  if (!w.webhookStub) return;
  const external = rows.find((r) => r.id === delivered)!.external_order_id;
  const shipped = await expectStubEvent(request, w.hookPath, "order.shipped", (e) => e.data?.order?.external_order_id === external);
  expect(shipped.data?.shipment?.tracking_number).toBeTruthy();
  await expectStubEvent(request, w.hookPath, "order.delivered", (e) => e.data?.order?.external_order_id === external);
});

test("channels › hct tracking file and scan on mobile", async ({ request }) => {
  const page = w.owner.page;
  const ids = [1, 2].map((n) => `${uniqueName("HOME").replace(/[^A-Za-z0-9-]/g, "")}-${n}`);
  for (const id of ids) {
    const res = await openApi(request, w.baseURL, w.liveKey, "POST", "/orders", websiteOrderBody(id, "A002", "seller_home"));
    expect(res.status(), await res.text()).toBe(201);
  }
  await Promise.all(ids.map((id) => channelOrder(id)));

  // 上傳「訂單編號＋託運單號」檔案：欄名不是系統的名稱，由使用者點選兩欄
  await open(page, "/erp/logistics/shipping", "page-shipping");
  await page.getByTestId("shipping-tab-home").click();
  await page.getByTestId("home-upload").click();
  await page.getByTestId("home-carrier").selectOption("hct");
  const csv = `我的單號,物流編號\n${ids[0]},6800000001\n`;
  await page.getByTestId("import-file").setInputFiles({ name: "hct.csv", mimeType: "text/csv", buffer: Buffer.from(`﻿${csv}`, "utf-8") });
  await expect(page.getByTestId("import-mapping")).toBeVisible();
  await page.getByTestId("map-col-0").selectOption({ label: "這是訂單編號 *" });
  await page.getByTestId("map-col-1").selectOption({ label: "這是託運單號 *" });
  await page.getByTestId("import-map-save").click();
  await expect(page.getByTestId("import-summary")).toContainText("可以匯入 1 列");
  await page.getByTestId("import-confirm").click();
  await expect(page.getByTestId("import-done")).toBeVisible({ timeout: 60_000 });
  await expect.poll(async () => (await channelOrder(ids[0])).status, { timeout: 60_000 }).toBe("shipped");

  // 手機（390px）刷單號完成第二張，畫面不左右捲動
  await page.setViewportSize({ width: 390, height: 844 });
  await open(page, "/erp/logistics/shipping", "page-shipping");
  await page.getByTestId("shipping-tab-home").click();
  await page.getByTestId("home-scan").click();
  await page.getByTestId("home-carrier").selectOption("hct");
  await expect(page.getByTestId("scan-mode")).toBeVisible();
  await page.getByTestId("scan-order").fill(ids[1]);
  await page.getByTestId("scan-order").press("Enter");
  await page.getByTestId("scan-tracking").fill("6800000002");
  await page.getByTestId("scan-tracking").press("Enter");
  await expect(page.getByTestId("scan-ok")).toBeVisible({ timeout: 30_000 });
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await expect.poll(async () => (await channelOrder(ids[1])).status, { timeout: 60_000 }).toBe("shipped");
  await page.setViewportSize({ width: 1280, height: 720 });
});

test("channels › shopee payout into accounting", async ({ browser }) => {
  // 會計（受邀的成員）在撥款對帳頁上傳蝦皮「我的進帳」報表
  const context = await browser.newContext({ baseURL: w.baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  const page = await context.newPage();
  const api = new ProdApi(context.request, w.baseURL);
  // 以邀請建立帳號後就是登入狀態（與頁面共用 cookie）
  await inviteAndSignup(w.owner.api, w.company, api, "chn-acct", "王會計", ["accountant"]);
  await open(page, "/erp/accounting/payouts", "page-payouts");
  await page.getByTestId("payout-upload-input").setInputFiles(channelFixture("shopee_income.xlsx"));
  const ask = page.getByTestId("payout-upload-ask-account");
  await expect(page.getByTestId("payout-preview-statements").or(ask)).toBeVisible({ timeout: 30_000 });
  if (await ask.isVisible()) await page.getByTestId(`payout-upload-account-${w.shopee}`).click();
  // 預檢：兩次撥款與各自的淨額
  const statements = page.getByTestId("payout-preview-statements");
  await expect(statements).toBeVisible({ timeout: 30_000 });
  await expect(statements.locator("[data-testid^=payout-statement-file]")).toHaveCount(2);
  await expect(statements).toContainText("15,829");
  await expect(statements).toContainText("23,791");
  await page.getByTestId("payout-confirm").click();
  await expect(page.getByTestId("payout-preview-results")).toBeVisible({ timeout: 60_000 });
  // 清單出現兩筆還沒入帳（待比對）的撥款
  await open(page, "/erp/accounting/payouts", "page-payouts");
  await expect(page.getByTestId("payouts-list").locator("[data-testid^=payout-row-]")).toHaveCount(2);
  await expect(page.getByTestId("payouts-list")).toContainText("還沒入帳");
  await context.close();
});

test("channels › credentials masked", async () => {
  const page = w.owner.page;
  const password = `pw-${Date.now()}-9876`;
  await open(page, "/erp/channels/connect", "page-channel-connect");
  await page.getByTestId("wizard-kind-momo_supplier").click();
  await page.getByTestId("wizard-shop-name").fill("momo 供應商");
  await page.getByTestId("wizard-shop-id").fill(uniqueName("V").replace(/[^A-Za-z0-9]/g, "").slice(0, 20));
  await page.getByTestId("wizard-shop-save").click();
  await expect(page.getByTestId("wizard-credentials")).toBeVisible();
  await page.getByTestId("wizard-cred-vendor_code").fill("V0001");
  await page.getByTestId("wizard-cred-password").fill(password);
  await page.getByTestId("wizard-cred-otp_last3").fill("123");
  await page.getByTestId("wizard-cred-save").click();
  await expect(page.getByTestId("wizard-cred-status")).toContainText("已設定（末四碼 9876）");
  // 輸入欄已清空，畫面上沒有原文
  await expect(page.getByTestId("wizard-cred-password")).toHaveValue("");
  expect(await page.content()).not.toContain(password);
  // 通路頁的卡片也只有末四碼，重新整理後仍看不到原文
  await open(page, "/erp/channels", "page-channels");
  await page.reload();
  await expect(page.getByTestId("page-channels")).toBeVisible();
  await expect(page.getByTestId("channel-cards")).toContainText("已設定（末四碼 9876）");
  expect(await page.content()).not.toContain(password);
});

test("channels › momo store e106 invoice by momo", async () => {
  // 子專案 4 情境五的延續（裁定 R-31）：momo 商店的訂單出貨後，發票由 momo 開立，這裡不開
  const page = w.owner.page;
  await createChannelAccount(w.owner.api, w.company, "momo_store", "momo 商店", uniqueName("momo").replace(/[^A-Za-z0-9]/g, ""));
  await uploadReport(page, channelFixture("momo_store_e106.xlsx"));
  await expect(page.getByTestId("preview-headline")).toContainText("E106");
  await confirmImport(page);
  const order = await channelOrder("20261101000001");
  expect(order.sales_order).not.toBeNull();
  const shipment = await shipOrder(w.owner.api, w.company, order.sales_order!.id);
  await open(page, `/erp/sales/shipments/${shipment.id}`, "invoice-panel");
  await expect(page.getByTestId("invoice-panel-issuer")).toHaveText("由momo開立，不需要你開");
  // 開不開發票在出貨單過帳時就決定了（同一個交易）；再等背景的事件處理確實讀過這張出貨單
  // （入帳的讀取方已經為它建立傳票、或記成入帳待處理），之後仍沒有任何發票。只用條件等待，不固定 sleep
  await expect
    .poll(async () => {
      const vouchers = await apiGet<{ items: unknown[] }>(w.owner.api, `/api/v1/accounting/vouchers?source_doc_id=${encodeURIComponent(shipment.id)}`, w.company);
      if (vouchers.items.length) return true;
      const pending = await apiGet<{ items: { doc_id: string | null }[] }>(w.owner.api, "/api/v1/accounting/posting/pending", w.company);
      return pending.items.some((p) => p.doc_id === shipment.id);
    }, { timeout: 60_000 })
    .toBe(true);
  expect(await invoicesOf(w.owner.api, w.company, "shipment", shipment.id)).toEqual([]);
});
