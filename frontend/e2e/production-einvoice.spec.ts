import { expect, test, type Browser, type BrowserContext, type Page } from "@playwright/test";
import {
  addMonths,
  apiGet,
  confirmedOrder,
  createCompany,
  createCustomerId,
  inviteAndSignup,
  invoicesOf,
  ProdApi,
  registerVerified,
  returnShipment,
  setOpeningDate,
  shipOrder,
  shopeeMonthlySettlement,
  stubMode,
  stubUrlProblem,
  STUB_KEYS,
  taipeiDay,
  uniqueName,
  validTaxId,
  type Account,
} from "./production";

/**
 * 電子發票情境（子專案 4 Task 15）：零售公司開通電子發票，出貨自動開立、載具與捐贈、有統編的證明聯、
 * 蝦皮代收轉付的月結彙總發票、momo 代開、退回折讓與作廢、綠界斷線後重試、營業稅第 2 步與門市銷售
 * 的外部發票。
 *
 * 對專用的 e2e 環境執行（全新的資料庫、正式模式加 worker、它自己的 Mailpit，見 README「測試」）：
 * 綠界測試替身在主機上啟動，或以獨立的 `docker-compose.einvoice-e2e.yaml`（自己的 compose project，
 * 只有替身）啟動；e2e 的後端與 worker 以 `EINVOICE__ECPAY_BASE_URL_OVERRIDE` 指到替身。切換替身模式要
 * `E2E_ECPAY_STUB_URL`（沒有預設值、只能是本機；沒設時整個檔案略過）。替身的金鑰是自編的假值。
 * 絕對不要指向你平常使用的 docker compose 環境。
 *
 * 九個步驟依序共用同一家公司（每次執行都用新的 email、公司名稱與統一編號）。帳號、公司、商品與
 * 訂單走 API，情境要看的操作走介面。
 */

const TEA = "4710000003015";
const NO_DEBIT_CREDIT = /借方|貸方|借貸|分錄|科目代碼/;

interface Actor {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  account: Account;
}

interface World {
  owner: Actor;
  company: string;
  customer: string;
  tea: string;
  store: string;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 300_000 });
test.skip(stubUrlProblem() !== null, stubUrlProblem() ?? "");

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

/** 發票清單以來源單號查詢，等到列出 `count` 張、每張都是 `status`（背景開立需要一點時間）。 */
async function expectInvoices(page: Page, q: string, count: number, status: string): Promise<void> {
  await expect(async () => {
    await open(page, "/erp/einvoice/invoices", "page-einv-invoices");
    await page.getByTestId("einv-q").fill(q);
    await page.getByTestId("einv-search").click();
    await expect(page.getByTestId("einv-row")).toHaveCount(count, { timeout: 3_000 });
    for (const s of await page.getByTestId("einv-row-status").allInnerTexts()) expect(s.trim()).toBe(status);
  }).toPass({ timeout: 60_000 });
}

/** 一張出貨單的第一張發票 id（等背景建立）。 */
async function invoiceIdOf(shipment: string): Promise<string> {
  let id: string | null = null;
  await expect
    .poll(async () => {
      id = (await invoicesOf(w.owner.api, w.company, "shipment", shipment))[0]?.invoice_id ?? null;
      return id;
    }, { timeout: 30_000 })
    .not.toBeNull();
  return id as unknown as string;
}

/** 一張出貨單的發票狀態（等背景處理到 `status`）。 */
async function expectInvoiceStatus(shipment: string, status: string): Promise<void> {
  await expect
    .poll(async () => (await invoicesOf(w.owner.api, w.company, "shipment", shipment)).map((v) => v.status).join(","), { timeout: 60_000 })
    .toBe(status);
}

async function consumerOrder(fields: Record<string, unknown>, qty = "1"): Promise<{ id: string; docNo: string }> {
  const order = await confirmedOrder(w.owner.api, w.company, [{ item_id: w.tea, qty, unit_price_minor: 10500 }], { customer_id: w.customer, ...fields });
  return shipOrder(w.owner.api, w.company, order);
}

test.beforeAll(async ({ browser, request }, info) => {
  const baseURL = info.project.use.baseURL as string;
  await stubMode(request, "ok");
  // 先確認後端連的是測試替身，再寫入任何業務資料。電子發票設定是公司範圍的，所以最少要先有帳號與
  // 公司才讀得到；這兩筆寫入不會呼叫加值中心（production-target 已經確認目標是專用的 e2e 環境）
  const owner = await actor(browser, baseURL, "einv-owner", "張老闆");
  const company = await createCompany(owner.api, uniqueName("晴天商行"));
  const settings = await apiGet<{ stub: boolean }>(owner.api, "/api/v1/einvoice/settings", company);
  expect(settings.stub, "後端沒有設定 EINVOICE__ECPAY_BASE_URL_OVERRIDE（綠界測試替身）").toBe(true);
  // 開帳日放在上個月 1 號：蝦皮月結對帳單是上個月的
  await setOpeningDate(owner.api, company, `${addMonths(taipeiDay().slice(0, 7), -1)}-01`);
  const customer = await createCustomerId(owner.api, company, uniqueName("散客"));
  const tea = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { name: "茉莉綠茶", barcode: TEA, sale_price_minor: 10500 }, { company })).result;
  const store = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/warehouses", { name: "中山店", kind: "store" }, { company })).result;
  const houses = await apiGet<{ items: { id: string; name: string }[] }>(owner.api, "/api/v1/inventory/warehouses", company);
  const main = houses.items.find((h) => h.name === "總倉")!.id;
  const opening = await owner.api.ok<{ result: string }>(
    "POST",
    "/api/v1/inventory/openings",
    { lines: [{ item_id: tea, warehouse_id: main, qty: "500", unit_cost_minor: 6000 }, { item_id: tea, warehouse_id: store, qty: "100", unit_cost_minor: 6000 }] },
    { company },
  );
  const ob = await apiGet<{ row_version: number }>(owner.api, `/api/v1/inventory/openings/${opening.result}`, company);
  await owner.api.ok("POST", `/api/v1/inventory/openings/${opening.result}/post`, {}, { company, recordVersion: ob.row_version });
  // API 登入的 cookie 與頁面共用，頁面已經是登入狀態
  w = { owner, company, customer, tea, store };
});

test.afterAll(async ({ request }) => {
  // 下一個檔案不受斷線模式影響
  if (!stubUrlProblem()) await stubMode(request, "ok");
  await w?.owner.context.close();
});

test("einvoice › setup wizard", async () => {
  const page = w.owner.page;
  await open(page, "/erp/einvoice/setup", "page-einv-setup");
  await expect(page.getByTestId("setup-stub")).toContainText("目前連的是綠界測試替身");

  // 1. 賣方資料
  await page.getByTestId("setup-seller-name").fill("晴天商行有限公司");
  await page.getByTestId("setup-seller-address").fill("臺北市中正區重慶南路一段 1 號");
  await page.getByTestId("setup-seller-person").fill("張晴天");
  await page.getByTestId("setup-seller-phone").fill("02-2345-6789");
  await page.getByTestId("setup-seller-save").click();
  await expect(page.getByTestId("setup-step-state-seller")).toHaveText("已完成");

  // 2. 測試環境的替身金鑰與測試連線
  const testKeys = page.getByTestId("credential-test");
  await testKeys.getByTestId("credential-test-merchant-input").fill(STUB_KEYS.merchant_id);
  await testKeys.getByTestId("credential-test-key").fill(STUB_KEYS.hash_key);
  await testKeys.getByTestId("credential-test-iv").fill(STUB_KEYS.hash_iv);
  await testKeys.getByTestId("credential-test-save").click();
  await expect(testKeys.getByTestId("credential-test-status")).toContainText("已設定");
  await testKeys.getByTestId("credential-test-test").click();
  await expect(testKeys.getByTestId("credential-test-notice")).toContainText("連線成功");
  await expect(page.getByTestId("setup-step-state-credentials")).toHaveText("已完成");

  // 3. 同步字軌：字軌頁列出替身的 ST 區間與剩餘號碼
  await page.getByTestId("setup-tracks-sync").click();
  await expect(page.getByTestId("setup-step-state-tracks")).toHaveText("已完成");
  await page.getByTestId("setup-tracks-link").click();
  await expect(page.getByTestId("page-einv-tracks")).toBeVisible();
  const st = page.getByTestId("tracks-row").filter({ hasText: "ST" }).first();
  await expect(st).toBeVisible();
  await expect(st.getByTestId("tracks-remaining")).toHaveText(/^[1-9][0-9,]*$/);

  // 4. 試開 B2C 與 B2B，再各自作廢
  await open(page, "/erp/einvoice/setup", "page-einv-setup");
  for (const kind of ["b2c", "b2b"]) {
    await page.getByTestId(`setup-trial-${kind}`).click();
    await expect(page.getByTestId("setup-notice-trial").first()).toContainText("這張是測試發票，不會列入營業稅");
  }
  const trials = page.getByTestId("setup-trials");
  await expect(trials.locator("li")).toHaveCount(2);
  for (let i = 0; i < 2; i++) {
    const voidButton = trials.locator('[data-testid^="setup-trial-void-"]').first();
    await voidButton.click();
    await expect(trials.locator('[data-testid^="setup-trial-void-"]')).toHaveCount(1 - i);
  }
  await expect(page.getByTestId("setup-step-state-trial")).toHaveText("已完成");

  // 5. 正式環境的金鑰（替身同一組）、確認後啟用
  const liveKeys = page.getByTestId("credential-live");
  await liveKeys.getByTestId("credential-live-merchant-input").fill(STUB_KEYS.merchant_id);
  await liveKeys.getByTestId("credential-live-key").fill(STUB_KEYS.hash_key);
  await liveKeys.getByTestId("credential-live-iv").fill(STUB_KEYS.hash_iv);
  await liveKeys.getByTestId("credential-live-save").click();
  await expect(liveKeys.getByTestId("credential-live-status")).toContainText("已設定");
  await liveKeys.getByTestId("credential-live-test").click();
  await expect(liveKeys.getByTestId("credential-live-notice")).toContainText("連線成功");
  await page.getByTestId("setup-confirm").check();
  await page.getByTestId("setup-activate").click();
  await expect(page.getByTestId("setup-status")).toContainText("已啟用");
  await expect(page.getByTestId("setup-step-state-live")).toHaveText("已完成");
  await expect(page.locator("body")).not.toContainText(NO_DEBIT_CREDIT);
});

test("einvoice › b2c carrier and donation", async () => {
  const page = w.owner.page;
  const carrier = await consumerOrder({ carrier_type: "3J0002", carrier_id: "/ABC1234", buyer: { email: "buyer@example.com" } });
  const donation = await consumerOrder({ npoban: "168001", buyer: { email: "buyer@example.com" } });
  await expectInvoiceStatus(carrier.id, "issued");
  await expectInvoiceStatus(donation.id, "issued");
  await expectInvoices(page, carrier.docNo, 1, "已開立");
  await expectInvoices(page, donation.docNo, 1, "已開立");
  // 明細的載具只顯示遮罩
  await open(page, `/erp/einvoice/invoices/${await invoiceIdOf(carrier.id)}`, "page-einv-invoice");
  await expect(page.getByTestId("einv-carrier")).toContainText("/AB•••••");
  await expect(page.getByTestId("einv-status")).toHaveText("已開立");
});

test("einvoice › b2b proof pdf", async () => {
  const page = w.owner.page;
  const shipment = await consumerOrder({ buyer_tax_id: validTaxId(), invoice_title: "好客股份有限公司", buyer: { email: "ap@example.com" } });
  await expectInvoiceStatus(shipment.id, "issued");
  await open(page, `/erp/einvoice/invoices/${await invoiceIdOf(shipment.id)}`, "page-einv-invoice");
  const download = page.waitForEvent("download");
  await page.getByTestId("einv-action-proof").click();
  const file = await download;
  expect(file.suggestedFilename()).toMatch(/\.pdf$/);
  const path = await file.path();
  const { readFile } = await import("node:fs/promises");
  expect((await readFile(path)).subarray(0, 5).toString()).toBe("%PDF-");
});

test("einvoice › shopee collect and remit monthly draft", async () => {
  const page = w.owner.page;
  const shopee = (await w.owner.api.ok<{ result: string }>("POST", "/api/v1/sales/channel-accounts", { kind: "shopee", display_name: "蝦皮", external_shop_id: uniqueName("SHOP") }, { company: w.company })).result;
  // 通路模式設為蝦皮代收轉付（介面）
  await open(page, "/erp/einvoice/channel-modes", "page-einv-channel-modes");
  const section = page.getByTestId(`mode-${shopee}`);
  await section.getByTestId("mode-option-shopee_collect_and_remit").check();
  await section.getByTestId("mode-save").click();
  await expect(section.getByTestId("mode-current")).toContainText("蝦皮代收轉付");

  // 以 SP3 的撥款資料 API 產生上個月的月結請求，發票頁出現等待確認的彙總發票草稿
  await shopeeMonthlySettlement(w.owner.api, w.company, shopee, 31500);
  await open(page, "/erp/einvoice/invoices?tab=attention", "page-einv-invoices");
  const item = page.getByTestId("einv-attention-draft_waiting");
  await expect(item).toContainText("通路彙總發票草稿 31,500 元等待確認");
  await item.getByTestId("einv-attention-link").click();
  await expect(page.getByTestId("page-einv-invoice")).toBeVisible();
  await expect(page.getByTestId("page-einv-invoice")).toContainText("統編 56801904");

  // 確認開立：補上買方名稱與地址
  await page.getByTestId("einv-action-issue-draft").click();
  await page.getByTestId("einv-dialog-name").fill("新加坡商蝦皮娛樂電商有限公司台灣分公司");
  await page.getByTestId("einv-dialog-address").fill("臺北市信義區");
  // 等確認開立的請求回來再重新整理：送出中就重新整理會中斷請求，畫面記下「上次操作的結果尚未確認」，
  // 之後同一頁的操作（第 9 步的單張登錄）都會被擋下
  const issued = page.waitForResponse((r) => r.request().method() === "POST" && r.url().includes("/issue-draft"));
  await page.getByTestId("einv-dialog-submit").click();
  expect((await issued).ok()).toBeTruthy();
  await expect(async () => {
    await page.reload();
    await expect(page.getByTestId("einv-status")).toHaveText("已開立", { timeout: 3_000 });
  }).toPass({ timeout: 60_000 });
});

test("einvoice › momo label", async () => {
  const page = w.owner.page;
  // momo 商店的通路帳號（預設 momo 代開）：由 momo 開給買家，這裡不開
  const momo = (await w.owner.api.ok<{ result: string }>("POST", "/api/v1/sales/channel-accounts", { kind: "momo_store", display_name: "momo 晴天店", external_shop_id: uniqueName("MOMO") }, { company: w.company })).result;
  const res = await apiGet<{ responsibility: string; issuer_label: string }>(w.owner.api, `/api/v1/einvoice/responsibility?channel_account_id=${momo}`, w.company);
  expect(res.issuer_label).toBe("由momo開立，不需要你開");
  await open(page, "/erp/einvoice/channel-modes", "page-einv-channel-modes");
  await expect(page.getByTestId(`mode-${momo}`)).toContainText("由momo開立，不需要你開");
  // 通路訂單要由子專案 5 的通路串接建立（目前沒有 HTTP 入口），出貨單畫面與發票清單的部分待子專案 5
});

test("einvoice › return allowance and void", async () => {
  const page = w.owner.page;
  // 部分退回 → 折讓單
  const partial = await consumerOrder({ carrier_type: "3J0002", carrier_id: "/ABC1234" }, "2");
  await expectInvoiceStatus(partial.id, "issued");
  await returnShipment(w.owner.api, w.company, partial.id, "1");
  const partialInvoice = await invoiceIdOf(partial.id);
  await expect(async () => {
    await open(page, `/erp/einvoice/invoices/${partialInvoice}`, "page-einv-invoice");
    await expect(page.getByTestId("einv-allowances").locator("li")).toHaveCount(1, { timeout: 3_000 });
    await expect(page.getByTestId("einv-allowed")).toContainText("已折讓 105 元", { timeout: 3_000 });
  }).toPass({ timeout: 60_000 });

  // 整筆退回（同一期）→ 原發票作廢
  const whole = await consumerOrder({ carrier_type: "3J0002", carrier_id: "/ABC1234" });
  await expectInvoiceStatus(whole.id, "issued");
  await returnShipment(w.owner.api, w.company, whole.id, "1");
  await expectInvoiceStatus(whole.id, "voided");
  await expectInvoices(page, whole.docNo, 1, "已作廢");
});

test("einvoice › outage and retry", async ({ request }) => {
  // 替身的 down 回 HTTP 503：開立是寫入，系統不知道綠界有沒有開出（不是確定沒送到），所以不給「重試」，
  // 而是在背景先查詢再決定要不要重送（T3／T13）。這裡驗證：斷線時發票是「處理中」並說明系統會先
  // 查詢再決定是否重送；恢復後不用任何操作就開出。「需要處理」要重試超過 3 次（約 7 分鐘以上）才列出，不在這裡等。
  const page = w.owner.page;
  await stubMode(request, "down");
  try {
    const shipment = await consumerOrder({ carrier_type: "3J0002", carrier_id: "/ABC1234" });
    const invoice = await invoiceIdOf(shipment.id);
    await open(page, `/erp/einvoice/invoices/${invoice}`, "page-einv-invoice");
    await expect(async () => {
      await page.reload();
      await expect(page.getByTestId("einv-last-error")).toContainText("沒有收到確定的回應", { timeout: 3_000 });
    }).toPass({ timeout: 60_000 });
    await expect(page.getByTestId("einv-status")).toHaveText("處理中");
    await stubMode(request, "ok");
    await expect(async () => {
      await page.reload();
      await expect(page.getByTestId("einv-status")).toHaveText("已開立", { timeout: 3_000 });
    }).toPass({ timeout: 240_000, intervals: [5_000] });
    await expect(page.getByTestId("einv-last-error")).toHaveCount(0);
  } finally {
    await stubMode(request, "ok");
  }
});

test("einvoice › accountant vat data", async ({ browser }, info) => {
  // 前面的情境開出 7 張（載具、捐贈、統編、蝦皮彙總、部分退回、整筆退回、斷線後開出），整筆退回作廢
  // 1 張，部分退回折讓含稅 105 元（未稅 100、稅 5）
  const baseURL = info.project.use.baseURL as string;
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  try {
    const api = new ProdApi(context.request, baseURL);
    // 以邀請建立帳號後已經登入（cookie 與頁面共用）
    await inviteAndSignup(w.owner.api, w.company, api, "einv-acct", "李會計", ["accountant"]);
    const page = await context.newPage();
    // 本期（今天所在的雙月營業稅期）
    const periods = await apiGet<{ period: string }[]>(api, "/api/v1/accounting/vat-periods", w.company);
    const month = Number(taipeiDay().slice(5, 7));
    const roc = Number(taipeiDay().slice(0, 4)) - 1911;
    const code = `${roc}${String(month % 2 === 0 ? month : month + 1).padStart(2, "0")}`;
    expect(periods.map((p) => p.period)).toContain(code);

    // 後端的數字：使用與作廢張數、銷項稅額、退回及折讓
    type Cells = { label: string; net: number; tax: number };
    const detail = await apiGet<{ steps: { key: string; summary?: string; text?: string }[]; tables: { output: { rows: { key: string; cells: Cells }[] } } }>(
      api,
      `/api/v1/accounting/vat-periods/${code}`,
      w.company,
    );
    const rows = Object.fromEntries(detail.tables.output.rows.map((r) => [r.key, r.cells]));
    expect(rows.returns, JSON.stringify(detail.tables.output.rows)).toBeTruthy();
    expect([rows.returns.net, rows.returns.tax]).toEqual([100, 5]);
    const taxTotal = detail.tables.output.rows.filter((r) => r.key !== "returns" && !r.key.endsWith("_returns")).reduce((sum, r) => sum + r.cells.tax, 0);
    expect(taxTotal).toBeGreaterThan(0);

    await open(page, `/erp/accounting/vat/${code}`, "page-vat");
    const output = page.getByTestId("vat-steps-step-output");
    const summary = (await output.innerText()).match(/銷項稅額 ([\d,]+) 元；使用發票 (\d+) 份、作廢 (\d+) 張/);
    expect(summary, await output.innerText()).not.toBeNull();
    const [, tax, used, voided] = summary as RegExpMatchArray;
    expect(Number(tax.replace(/,/g, ""))).toBeGreaterThan(0);
    expect(Number(used)).toBeGreaterThanOrEqual(7);
    expect(Number(voided)).toBe(1);
    // 畫面上「減：退回及折讓」那一列的數字欄正好是 100 與 5（逐格比對，不是整列含有「5」）
    const returnsRow = page.getByTestId("vat-table-output-row").filter({ hasText: "減：退回及折讓" });
    await expect(returnsRow).toHaveCount(1);
    await expect(returnsRow.locator("td.num")).toHaveText([String(rows.returns.net), String(rows.returns.tax)]);
    await expect(page.locator("body")).not.toContainText(NO_DEBIT_CREDIT);
    await page.getByTestId("vat-invoices-link").click();
    await expect(page.getByTestId("page-einv-invoices")).toBeVisible();
    await expect(page.getByTestId("einv-vat-period")).toBeVisible();
    await expect(page.getByTestId("einv-row").first()).toBeVisible();
  } finally {
    await context.close();
  }
});

test("einvoice › store sale external invoices", async () => {
  const page = w.owner.page;
  // 發票號碼：兩個大寫英文字母加 8 位數字，每次執行都不同
  const letters = String.fromCharCode(65 + Math.floor(Math.random() * 26), 65 + Math.floor(Math.random() * 26));
  const base = 10_000_000 + Math.floor(Math.random() * 80_000_000);
  const numbers = [`${letters}${base}`, `${letters}${base + 1}`];
  const csv = [
    "日期,條碼,數量,含稅金額,發票號碼,付款方式",
    `${taipeiDay()},${TEA},1,105,${numbers[0]},cash`,
    `${taipeiDay()},${TEA},2,210,${numbers[1]},cash`,
  ].join("\r\n");
  const batch = await w.owner.api.ok<{ result: string }>(
    "POST",
    "/api/v1/imports/store_sale/upload",
    { file_name: "pos.csv", content_base64: Buffer.from(`﻿${csv}`, "utf-8").toString("base64"), params: { warehouse_id: w.store, key_type: "barcode" } },
    { company: w.company },
  );
  await expect
    .poll(async () => (await apiGet<{ status: string }>(w.owner.api, `/api/v1/imports/batches/${batch.result}`, w.company)).status, { timeout: 30_000 })
    .toBe("checked");
  await w.owner.api.ok("POST", `/api/v1/imports/batches/${batch.result}/confirm`, {}, { company: w.company });
  for (const n of numbers) await expectInvoices(page, n, 1, "已登錄");

  // 單張登錄（介面）：收銀機漏匯入的一張，登錄後在發票清單看得到
  const single = `${letters}${base + 2}`;
  await open(page, "/erp/einvoice/external", "page-einv-external");
  const form = page.getByTestId("external-form");
  await expect(form).toHaveCount(1);
  await form.getByTestId("external-no").fill(single);
  await form.getByTestId("external-date").fill(taipeiDay());
  await form.getByTestId("external-total").fill("105");
  await form.getByTestId("external-submit").click();
  await expect(page.getByTestId("external-notice")).toHaveText(`已登錄發票 ${single}。`);
  await expect(form.getByTestId("external-error")).toHaveCount(0);
  await expectInvoices(page, single, 1, "已登錄");
});
