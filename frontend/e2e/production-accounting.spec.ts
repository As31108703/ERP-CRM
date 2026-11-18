import { expect, test, type Browser, type BrowserContext, type Locator, type Page } from "@playwright/test";
import {
  accountByRole,
  apiGet,
  bankStatementCsv,
  chartOfAccounts,
  closeCost,
  createCompany,
  createCustomerId,
  engageFirm,
  lastVatPeriod,
  lockMonth,
  monthEnd,
  postVoucher,
  ProdApi,
  registerVerified,
  setOpeningDate,
  uniqueName,
  validTaxId,
  taipeiDay,
  uiLogin,
  type Account,
} from "./production";
import type { MonthCloseOut } from "../src/api/types";

/**
 * 情境（子專案 3 §1 第 1–9 步）：零售公司「好日子商行」委任記帳事務所，從開帳、自動入帳、銀行與
 * 撥款對帳、費用、月結、記帳士確認與調整、營業稅 401，到報表與匯出。對 `docker-compose.production.yaml`
 * 起來的 frontend-prod（E2E_PROD_BASE_URL）、backend-prod、worker-prod 與 Mailpit 執行。
 *
 * 日期：月結與 401 只能做已經過完的月份，所以情境放在「今天之前最近一個整段過完的雙月營業稅期」
 * （`lastVatPeriod`，例如今天 11 月 → 9–10 月）：第一個月是開帳月，業務都發生在第二個月（下稱 M）。
 *
 * 九個步驟依序共用同一家公司（每次執行都用新的 email、公司名稱與統一編號），前一步失敗時後面的
 * 步驟跟著略過。帳號、公司、委任與基本資料走 API（節省時間，也避開每分鐘 30 次的驗證節流），
 * 情境要看的操作都走介面。
 */

const TEA = "4710000002018";
const OOLONG = "4710000002025";
const PERIOD = lastVatPeriod();
const OPENING_MONTH = PERIOD.first;
const M = PERIOD.second;
const OPENING_DAY = `${OPENING_MONTH}-01`;
const day = (d: number): string => `${M}-${String(d).padStart(2, "0")}`;
const yyyymm = (month: string): string => month.replace("-", "");
const monthNo = (month: string): number => Number(month.slice(5, 7));
const NO_DEBIT_CREDIT = /借方|貸方|借貸|分錄|科目代碼/;
const BANK_NAME = "臺灣銀行活存";
const BANK_ACCOUNT_NO = "0123-4567-8901";
const OPENING_BANK = 300000;

interface Actor {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  account: Account;
}

interface World {
  owner: Actor;
  bookkeeper: Actor;
  company: string;
  companyName: string;
  firmId: string;
  customerName: string;
  customerId: string;
  supplierName: string;
  shipmentNo?: string;
  channelName?: string;
  rentVoucherId?: string;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 300_000 });

async function actor(browser: Browser, baseURL: string, tag: string, name: string): Promise<Actor> {
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", acceptDownloads: true });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, tag, name);
  await api.login(account);
  return { context, page, api, account };
}

test.beforeAll(async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const owner = await actor(browser, baseURL, "acc-owner", "林老闆");
  const companyName = uniqueName("好日子商行");
  const company = await createCompany(owner.api, companyName);
  await setOpeningDate(owner.api, company, OPENING_DAY);
  const customerName = uniqueName("好客商行");
  const customerId = await createCustomerId(owner.api, company, customerName);
  const supplierName = uniqueName("大同茶行");
  await owner.api.ok("POST", "/api/v1/purchasing/suppliers", { name: supplierName, profile: { tax_id: validTaxId() } }, { company });
  // 商品與庫存期初開帳單：總倉與門市各一些綠茶、烏龍茶，合計 120,000 元
  const tea = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { name: "茉莉綠茶", barcode: TEA, sale_price_minor: 10500 }, { company })).result;
  const oolong = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/items", { name: "凍頂烏龍茶", barcode: OOLONG, sale_price_minor: 21000 }, { company })).result;
  const store = (await owner.api.ok<{ result: string }>("POST", "/api/v1/inventory/warehouses", { name: "中山店", kind: "store" }, { company })).result;
  const houses = await apiGet<{ items: { id: string; name: string }[] }>(owner.api, "/api/v1/inventory/warehouses", company);
  const main = houses.items.find((h) => h.name === "總倉")!.id;
  const opening = await owner.api.ok<{ result: string }>(
    "POST",
    "/api/v1/inventory/openings",
    {
      lines: [
        { item_id: tea, warehouse_id: main, qty: "1000", unit_cost_minor: 6000 },
        { item_id: oolong, warehouse_id: main, qty: "200", unit_cost_minor: 20000 },
        { item_id: tea, warehouse_id: store, qty: "200", unit_cost_minor: 6000 },
        { item_id: oolong, warehouse_id: store, qty: "40", unit_cost_minor: 20000 },
      ],
    },
    { company },
  );
  const ob = await apiGet<{ row_version: number }>(owner.api, `/api/v1/inventory/openings/${opening.result}`, company);
  await owner.api.ok("POST", `/api/v1/inventory/openings/${opening.result}/post`, {}, { company, recordVersion: ob.row_version });
  // 營業稅申報人資料（401 申報書與媒體檔的表頭需要）
  const settings = await apiGet<{ row_version: number }>(owner.api, "/api/v1/accounting/settings", company);
  await owner.api.ok(
    "PATCH",
    "/api/v1/accounting/settings",
    { vat_tax_registration_no: "123456789", vat_county_code: "A", vat_filer_mode: "1", vat_filer_id: "A123456789", vat_filer_name: "林老闆" },
    { company, recordVersion: settings.row_version },
  );
  // 記帳事務所（負責人自己當這家公司的記帳士）
  const bookkeeper = await actor(browser, baseURL, "acc-firm", "陳記帳士");
  const firmId = await engageFirm(owner.api, company, owner.account.email, bookkeeper.api, uniqueName("大明記帳事務所"));
  await owner.api.me();
  w = { owner, bookkeeper, company, companyName, firmId, customerName, customerId, supplierName };
});

test.afterAll(async () => {
  await w?.owner.context.close();
  await w?.bookkeeper.context.close();
});

/** 前往雜湊路由並等頁面出現。 */
async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

/** 單據頁目前的狀態；有錯誤訊息時是錯誤訊息（失敗時直接看到後端的說明）。 */
async function outcome(page: Page): Promise<string> {
  const err = page.getByTestId("doc-error");
  if (await err.count()) return `錯誤：${await err.innerText()}`;
  return (await page.getByTestId("doc-status").innerText()).trim();
}

/** 按「儲存」，等寫入回應與狀態是 `expected`。 */
async function save(page: Page, expected = "草稿"): Promise<void> {
  const written = page.waitForResponse((r) => ["POST", "PATCH"].includes(r.request().method()) && r.url().includes("/api/v1/"));
  await page.getByTestId("doc-save").click();
  await written;
  await expect.poll(() => outcome(page)).toBe(expected);
}

/** 按單據的主要按鈕（後端的 next_action），等狀態變成 `next`。 */
async function primary(page: Page, next: string): Promise<void> {
  const button = page.getByTestId("doc-primary");
  await expect(button).toBeEnabled();
  await button.click();
  await expect.poll(() => outcome(page)).toBe(next);
}

/** 在明細第 `i` 列填商品條碼、數量（與單價）；還沒有這一列時在上一列最後一格按 Enter 新增。 */
async function fillLine(page: Page, i: number, barcode: string, qty: string, price?: string): Promise<void> {
  if ((await page.getByTestId(`line-item-${i}`).count()) === 0) {
    await page.getByTestId(price !== undefined ? `line-unit_price-${i - 1}` : `line-qty-${i - 1}`).press("Enter");
    await expect(page.getByTestId(`line-item-${i}`)).toBeVisible();
  }
  await page.getByTestId(`line-item-${i}`).fill(barcode);
  await page.getByTestId(`line-qty-${i}`).fill(qty);
  if (price !== undefined) await page.getByTestId(`line-unit_price-${i}`).fill(price);
}

/** 下拉選單中文字含 `text` 的選項（往來對象的選項文字可能另帶編號）。 */
async function pickOption(select: Locator, text: string): Promise<void> {
  const option = select.locator("option", { hasText: text }).first();
  await expect(option).toBeAttached();
  await select.selectOption((await option.getAttribute("value")) ?? "");
}

/** 畫面不會左右捲動。 */
async function noHorizontalScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
}

/** 在開帳精靈加一個科目（以名稱搜尋後點第一個結果）並填金額。 */
async function openingLine(page: Page, search: string, amount: string): Promise<void> {
  await page.getByTestId("opening-add").click();
  const picker = page.getByTestId("opening-picker");
  await picker.getByTestId("opening-picker-q").fill(search);
  const option = picker.locator("button", { hasText: search }).first();
  await expect(option).toBeVisible();
  const code = ((await option.getAttribute("data-testid")) ?? "").replace("opening-picker-opt-", "");
  await option.click();
  const chart = await chartOfAccounts(w.owner.api, w.company);
  const account = chart.find((a) => a.code === code);
  expect(account, `科目 ${code}`).toBeTruthy();
  await page.getByTestId(`opening-amount-${account!.id}`).fill(amount);
}

/** 新增一筆期初未沖項目。 */
async function openItem(page: Page, item: { role: string; party: string; docNo: string; date: string; amount: string; due?: string }): Promise<void> {
  const section = page.getByTestId("opening-items");
  await section.getByTestId("opening-item-add").click();
  const form = section.getByTestId("opening-item-form");
  await form.getByTestId("opening-item-role").selectOption(item.role);
  const kind = item.role === "ap" ? "supplier" : "customer";
  const kindRadio = form.getByTestId(`opening-item-party-kind-${kind}`);
  if (await kindRadio.count()) await kindRadio.check();
  await form.getByTestId("opening-item-party-select-q").fill(item.party);
  await form.getByTestId("opening-item-party-select-q").press("Enter");
  await pickOption(form.getByTestId("opening-item-party-select"), item.party);
  await form.getByTestId("opening-item-doc-no").fill(item.docNo);
  await form.getByTestId("opening-item-doc-date").fill(item.date);
  if (item.due) await form.getByTestId("opening-item-due-date").fill(item.due);
  await form.getByTestId("opening-item-open").fill(item.amount);
  await form.getByTestId("opening-item-save").click();
  await expect(section.getByTestId("opening-item-form")).toHaveCount(0);
  await expect(section.locator('[data-testid^="opening-item-"]', { hasText: item.docNo }).first()).toBeVisible();
}

test("accounting › opening", async () => {
  const { page } = w.owner;
  await open(page, "/erp/accounting/opening", "page-acc-opening");
  // 第 1 步：系統已依《商業會計項目表》建好科目表
  await expect(page.getByTestId("opening-wf-step-chart")).toContainText("個科目");
  await open(page, "/erp/accounting/accounts", "page-acc-accounts");
  await expect(page.getByTestId("page-acc-accounts")).toContainText("庫存現金");

  // 第 2 步：從開帳精靈去新增銀行帳戶
  await open(page, "/erp/accounting/opening", "page-acc-opening");
  await page.getByTestId("opening-wf-fix-bank_accounts").click();
  await expect(page.getByTestId("page-acc-bank-accounts")).toBeVisible();
  await page.getByTestId("bank-create").click();
  await page.getByTestId("bank-field-display_name").fill(BANK_NAME);
  await page.getByTestId("bank-field-bank_code").fill("004");
  await page.getByTestId("bank-field-account_no").fill(BANK_ACCOUNT_NO);
  await page.getByTestId("bank-save").click();
  await expect(page.getByTestId("bank-form")).toHaveCount(0);
  await expect(page.locator('[data-testid^="bank-row-"]', { hasText: BANK_NAME })).toBeVisible();

  // 第 3 步：期初未沖項目（3 張應收、1 張應付）
  await open(page, "/erp/accounting/opening", "page-acc-opening");
  await expect(page.getByTestId("opening-wf-status-bank_accounts")).not.toHaveText("");
  const before = `${OPENING_MONTH.slice(0, 4)}-${OPENING_MONTH.slice(5, 7)}-01`;
  for (const [no, amount] of [
    ["SO-0901", "10500"],
    ["SO-0915", "21000"],
    ["SO-1003", "8400"],
  ] as const) {
    await openItem(page, { role: "ar", party: w.customerName, docNo: no, date: before, amount });
  }
  await openItem(page, { role: "ap", party: w.supplierName, docNo: "PI-1010", date: before, amount: "15750", due: monthEnd(OPENING_MONTH) });

  // 現金、銀行、股本、累積盈虧；存貨填自己帳上的數字核對
  await openingLine(page, "庫存現金", "50,000");
  await openingLine(page, BANK_NAME, "300,000");
  await openingLine(page, "普通股股本", "400,000");
  await openingLine(page, "累積盈虧", "94,150");
  await page.getByTestId("opening-control-input-inventory_goods").fill("120,000");
  await page.getByTestId("opening-save").click();
  await expect(page.getByTestId("opening-notice")).toHaveText("期初餘額已儲存。");
  await expect(page.getByTestId("opening-control-inventory_goods")).toContainText("存貨期初金額 120,000 元與庫存期初開帳單的 120,000 元相符");
  await expect(page.getByTestId("opening-error")).toHaveCount(0);

  // 過帳成功
  await page.getByTestId("opening-post").click();
  await expect(page.getByTestId("opening-notice")).toHaveText("開帳傳票已過帳，可以開始記帳了。");
  await expect(page.getByTestId("opening-voucher")).toBeVisible();
  await expect(page.getByTestId("opening-wf-status-balances")).toHaveText("完成");
});

test("accounting › auto vouchers", async () => {
  const { page } = w.owner;
  // 進貨（介面）：M 月 5 日跟大同茶行進 100 個綠茶
  await open(page, "/erp/purchasing/receipts/new", "page-pur_receipt");
  await pickOption(page.getByTestId("hdr-supplier_id"), w.supplierName);
  await page.getByTestId("hdr-doc_date").fill(day(5));
  await fillLine(page, 0, TEA, "100", "63");
  await page.getByTestId("line-warehouse-0").selectOption({ label: "總倉" });
  await save(page);
  await primary(page, "已過帳");
  const receiptNo = (await page.locator(".erp-doc__no").innerText()).trim();

  // 出貨（介面）：M 月 10 日的訂單，12 日出貨給好客商行 100 個（含稅單價 105 元）
  await open(page, "/erp/sales/orders/new", "page-sal_order");
  await pickOption(page.getByTestId("hdr-customer_id"), w.customerName);
  await page.getByTestId("hdr-doc_date").fill(day(10));
  const house = page.getByTestId("hdr-warehouse_id");
  if (await house.count()) await pickOption(house, "總倉");
  await fillLine(page, 0, TEA, "100", "105");
  await save(page);
  await primary(page, "已確認");
  await page.getByTestId("convert-shipment").click();
  await expect(page.getByTestId("page-sal_shipment")).toBeVisible();
  await page.getByTestId("hdr-doc_date").fill(day(12));
  await save(page);
  await primary(page, "已過帳");
  w.shipmentNo = (await page.locator(".erp-doc__no").innerText()).trim();
  expect(w.shipmentNo).toMatch(/^SH-/);

  // 匯入門市銷售（介面）：M 月 15 日中山店的收銀機檔，欄名是收銀機自己的，第一次要點選
  const csv = ["交易日,條碼,件數,小計,收款", `${day(15)},${TEA},3,315,現金`, `${day(15)},${OOLONG},1,210,現金`].join("\r\n");
  await open(page, "/erp/retail/store-sales/import", "page-store-sale-import");
  await page.getByTestId("import-store").selectOption({ label: "中山店" });
  await page.getByTestId("import-file").setInputFiles({ name: "pos.csv", mimeType: "text/csv", buffer: Buffer.from(`﻿${csv}`, "utf-8") });
  await expect(page.getByTestId("import-mapping")).toBeVisible();
  await page.getByTestId("map-col-0").selectOption({ label: "這是日期 *" });
  await page.getByTestId("map-col-1").selectOption({ label: "這是條碼 *" });
  await page.getByTestId("map-col-2").selectOption({ label: "這是數量 *" });
  await page.getByTestId("map-col-3").selectOption({ label: "這是含稅金額 *" });
  await page.getByTestId("map-col-4").selectOption({ label: "這是付款方式" });
  await page.getByTestId("enum-payment-現金").selectOption({ label: "現金" });
  await page.getByTestId("import-map-save").click();
  await expect(page.getByTestId("import-summary")).toHaveText("可以匯入 2 列、有問題 0 列");
  await page.getByTestId("import-confirm").click();
  await expect(page.getByTestId("import-result")).toContainText("已建立 1 張門市銷售單");

  // 傳票頁幾秒內出現對應的傳票（背景入帳）；每張第一行是白話說明
  await open(page, "/erp/accounting/vouchers", "page-acc-vouchers");
  const rows = page.locator('[data-testid^="voucher-row-"]');
  const shipmentText = `出貨單 ${w.shipmentNo} 出貨給${w.customerName}，還沒收錢：記一筆應收帳款 10,500 元，其中銷貨收入 10,000 元、銷項稅額 500 元`;
  await expect(async () => {
    await page.reload();
    await expect(page.getByTestId("page-acc-vouchers")).toBeVisible();
    await expect(rows.filter({ hasText: shipmentText })).toHaveCount(1, { timeout: 2_000 });
    await expect(rows.filter({ hasText: receiptNo })).toHaveCount(1, { timeout: 2_000 });
    await expect(rows.filter({ hasText: "門市" })).not.toHaveCount(0, { timeout: 2_000 });
  }).toPass({ timeout: 30_000 });

  // 老闆的預設檢視：打開出貨的傳票，畫面不出現借貸字詞
  await rows.filter({ hasText: shipmentText }).getByRole("link").first().click();
  await expect(page.getByTestId("page-acc-voucher")).toBeVisible();
  await expect(page.getByTestId("page-acc-voucher")).toContainText(shipmentText);
  // 預設是「錢的流向」：整頁不出現「借方」「貸方」，流向與摘要也沒有借貸字詞（「借貸分錄」只是切換按鈕）
  await expect(page.getByTestId("voucher-view-flow")).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByTestId("voucher-flow")).toBeVisible();
  await expect(page.getByTestId("voucher-flow")).not.toContainText(NO_DEBIT_CREDIT);
  await expect(page.getByTestId("voucher-summary")).not.toContainText(NO_DEBIT_CREDIT);
  await expect(page.getByTestId("page-acc-voucher")).not.toContainText(/借方|貸方/);
});

/**
 * 銀行對帳單：上傳銀行自己欄名的 Big5 CSV，第一次要點選每一欄是什麼（之後同一家銀行的格式會記住），
 * 確認匯入後前往這份對帳單。`rows` 每列是（日期、摘要、支出、存入、餘額、備註）。
 */
async function importStatement(page: Page, rows: (string | number)[][], firstTime: boolean): Promise<void> {
  const header = ["帳務日期", "交易說明", "提款金額", "存款金額", "帳戶餘額", "附言"];
  await open(page, "/erp/accounting/bank", "page-bank");
  await page.getByTestId("bank-account").selectOption({ label: BANK_NAME });
  await page.getByTestId("import-file").setInputFiles({ name: "statement.csv", mimeType: "text/csv", buffer: bankStatementCsv(header, rows) });
  const mapping = page.getByTestId("import-mapping");
  const review = page.getByTestId("import-review");
  if (firstTime) {
    // 第一次：系統不認得這家銀行的欄名，要點選每一欄是什麼
    await expect(mapping).toBeVisible();
    await expect(review).toHaveCount(0);
    for (const [i, label] of ["這是交易日 *", "這是摘要", "這是支出", "這是存入", "這是餘額", "這是備註"].entries()) {
      await page.getByTestId(`map-col-${i}`).selectOption({ label });
    }
    await page.getByTestId("import-map-save").click();
  } else {
    // 之後同樣格式的檔案自動套用記住的欄位
    await expect(review).toBeVisible();
    await expect(mapping).toHaveCount(0);
  }
  await expect(page.getByTestId("import-summary")).toHaveText(`可以匯入 ${rows.length} 列、有問題 0 列`);
  await page.getByTestId("import-confirm").click();
  await expect(page.getByTestId("bank-import-result")).toBeVisible();
  await page.getByTestId("bank-import-open").click();
  await expect(page.getByTestId("page-bank-statement")).toBeVisible();
}

const slash = (d: string): string => d.replaceAll("-", "/");

test("accounting › bank statement match", async () => {
  const { page } = w.owner;
  // 好客商行匯款 10,500 元，摘要寫出貨單號（本機沒有電子發票模組，出貨單沒有發票號碼可寫）
  await importStatement(page, [[slash(day(20)), `貨款 ${w.shipmentNo}`, "", 10500, OPENING_BANK + 10500, "好客商行匯款"]], true);
  const exact = page.getByTestId("recon-exact");
  await expect(exact).toContainText(`沖銷 ${w.shipmentNo} 的應收帳款`);
  // 只有一個對應時已預先勾選；按一次確認就產生收款
  await page.getByTestId("recon-confirm-all").click();
  await expect(page.getByTestId("recon-exact")).toHaveCount(0);
  await expect(page.getByTestId("recon-todo")).toContainText("都處理好了");

  // 這張出貨單的應收消失
  const items = await apiGet<{ items: { doc_no: string }[] }>(
    w.owner.api,
    `/api/v1/accounting/open-items?side=receivable&party_kind=customer&party_id=${w.customerId}&status=open`,
    w.company,
  );
  expect(items.items.map((i) => i.doc_no)).not.toContain(w.shipmentNo);
  expect(items.items.map((i) => i.doc_no).sort()).toEqual(["SO-0901", "SO-0915", "SO-1003"]);
});

test("accounting › shopee payout", async () => {
  const { page, api } = w.owner;
  const company = w.company;
  // 蝦皮通路與 38 筆訂單的應收（通路訂單的匯入屬於子專案 5，這裡以傳票直接記應收，帶平台訂單編號）
  w.channelName = "蝦皮";
  const channel = (await api.ok<{ result: string }>("POST", "/api/v1/sales/channel-accounts", { kind: "shopee", display_name: w.channelName, external_shop_id: uniqueName("SHOP") }, { company })).result;
  const chart = await chartOfAccounts(api, company);
  const orders = Array.from({ length: 38 }, (_, i) => ({ no: `${uniqueName("SPO")}${String(i + 1).padStart(2, "0")}`, total: 1050 + i * 21 }));
  const net = orders.reduce((sum, o) => sum + Math.round(o.total / 1.05), 0);
  const total = orders.reduce((sum, o) => sum + o.total, 0);
  await postVoucher(api, company, {
    voucher_date: day(18),
    summary: "蝦皮 38 筆訂單出貨",
    lines: [
      ...orders.map((o) => ({ account_id: accountByRole(chart, "ar"), debit: o.total, credit: 0, party_kind: "channel" as const, party_id: channel, channel_order_no: o.no })),
      { account_id: accountByRole(chart, "sales_revenue"), debit: 0, credit: net },
      { account_id: accountByRole(chart, "output_vat"), debit: 0, credit: total - net },
    ],
  });
  // 撥款資料（子專案 5 解析蝦皮撥款報表後寫入；這裡以 API 寫入）：每筆扣成交手續費 5%、金流費 2%
  const statementKey = uniqueName("SP-PAYOUT-");
  const lines = orders.map((o, i) => {
    const commission = Math.round(o.total * 0.05);
    const payment = Math.round(o.total * 0.02);
    return {
      line_seq: i + 1,
      line_kind: "order",
      channel_order_no: o.no,
      gross: o.total,
      fees: [
        { fee_kind: "commission", amount: commission },
        { fee_kind: "payment_fee", amount: payment },
      ],
      net: o.total - commission - payment,
    };
  });
  const payoutNet = lines.reduce((sum, l) => sum + l.net, 0);
  const payout = await api.ok<{ result: string }>(
    "POST",
    "/api/v1/accounting/payouts/statements",
    {
      channel_account_id: channel,
      kind: "payout",
      statement_key: statementKey,
      period_from: day(1),
      period_to: day(24),
      payout_date: day(25),
      net_amount: payoutNet,
      lines,
      source: "api",
    },
    { company },
  );

  // 撥款頁：38 筆全部相符，確認入帳
  await open(page, `/erp/accounting/payouts/${payout.result}`, "page-payout");
  await expect(page.getByTestId("payout-tab-exact")).toContainText("（38）");
  for (const key of ["amount_diff", "missing"]) {
    const tab = page.getByTestId(`payout-tab-${key}`);
    if (await tab.count()) await expect(tab).toContainText("（0）");
  }
  await page.getByTestId("payout-action-confirm").click();
  await expect(page.getByTestId("payout-head")).toContainText("已入帳");
  await expect(page.getByTestId("payout-clearing")).toContainText(`${w.channelName}待撥款`);

  // 銀行明細：蝦皮撥入的那筆錢（摘要有撥款編號）沖掉「蝦皮待撥款」
  await importStatement(page, [[slash(day(26)), "蝦皮撥款", "", payoutNet, OPENING_BANK + 10500 + payoutNet, statementKey]], false);
  await expect(page.getByTestId("recon-exact")).toBeVisible();
  await page.getByTestId("recon-confirm-all").click();
  await expect(page.getByTestId("recon-todo")).toContainText("都處理好了");
  await open(page, `/erp/accounting/payouts/${payout.result}`, "page-payout");
  await expect(page.getByTestId("payout-clearing")).toContainText(`${w.channelName}待撥款：0 元`);
});

/** 一張 1×1 的 PNG（發票照片）。 */
const PHOTO = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==", "base64");

test("accounting › rent expense on mobile", async () => {
  const { page } = w.owner;
  await page.setViewportSize({ width: 390, height: 844 });
  try {
    await open(page, "/erp/money/expenses/new", "page-expense");
    await page.getByTestId("expense-date").fill(day(25));
    await pickOption(page.getByTestId("expense-category"), "租金支出");
    await page.getByTestId("expense-description").fill(`${monthNo(M)} 月店面房租`);
    await page.getByTestId("expense-amount").fill("21000");
    await page.getByTestId("expense-has-invoice").check();
    const invoiceNo = `RT${String(Date.now()).slice(-8)}`;
    await page.getByTestId("expense-invoice-no").fill(invoiceNo);
    await page.getByTestId("expense-seller-tax-id").fill(validTaxId());
    await pickOption(page.getByTestId("expense-invoice-format"), "三聯式");
    await page.getByTestId("expense-paid-yes").check();
    await page.getByTestId("expense-pay-from").selectOption({ label: BANK_NAME });
    await page.getByTestId("attachment-file").setInputFiles({ name: "invoice.png", mimeType: "image/png", buffer: PHOTO });
    await expect(page.getByTestId("attachment-list")).toContainText("invoice.png");
    await noHorizontalScroll(page);
    await expect(page.getByTestId("page-expense")).not.toContainText(NO_DEBIT_CREDIT);
    await page.getByTestId("expense-save").click();
    await expect(page.getByTestId("expense-summary")).toBeVisible();
    await page.getByTestId("doc-primary").click();
    await expect(page.getByTestId("doc-status")).not.toHaveText("草稿");
    await expect(page.getByTestId("expense-summary")).toContainText(invoiceNo);
    await noHorizontalScroll(page);
    await expect(page.getByTestId("page-expense")).not.toContainText(NO_DEBIT_CREDIT);
  } finally {
    await page.setViewportSize({ width: 1280, height: 720 });
  }
});

/** 從月結頁「去處理」成本結算：走成本結算精靈結算 `month`。 */
async function costCloseFromMonthClose(page: Page, month: string): Promise<void> {
  await page.getByTestId("close-steps-fix-cost").click();
  await expect(page.getByTestId("page-cost-close")).toBeVisible();
  await page.getByTestId(`start-${yyyymm(month)}`).click();
  await expect(page.getByTestId("cost-wizard")).toBeVisible();
  await expect(page.getByTestId("check-ok").or(page.getByTestId("check-drafts"))).toBeVisible();
  if (await page.getByTestId("ack-drafts").isVisible()) await page.getByTestId("ack-drafts").check();
  await page.getByTestId("cost-next").click();
  await expect(page.getByTestId("preview-table")).toBeVisible();
  await page.getByTestId("cost-next").click();
  await expect(page.getByTestId("confirm-text")).toBeVisible();
  await page.getByTestId("cost-confirm").click();
  await expect(page.getByTestId("cost-done")).toBeVisible();
}

test("accounting › month close", async () => {
  const { page, api } = w.owner;
  // 開帳月沒有業務，先以 API 結算成本並結帳（M 月要等上個月結帳）
  await closeCost(api, w.company, yyyymm(OPENING_MONTH));
  await lockMonth(api, w.company, yyyymm(OPENING_MONTH));

  await open(page, `/erp/accounting/closing/${yyyymm(M)}`, "page-month-close");
  const steps = page.getByTestId("close-steps");
  await expect(steps).toBeVisible();
  // 未處理的項目都列出來，每一項有「去處理」：成本還沒結算
  await expect(page.getByTestId("close-steps-status-cost")).not.toHaveText("已完成");
  await expect(page.getByTestId("close-steps-fix-cost")).toBeVisible();
  await expect(page.getByTestId("close-lock")).toBeDisabled();
  await costCloseFromMonthClose(page, M);

  // 回到月結頁：其他提醒勾選「日後處理」後結帳
  await open(page, `/erp/accounting/closing/${yyyymm(M)}`, "page-month-close");
  await expect(async () => {
    await page.reload();
    await expect(page.getByTestId("close-steps-status-cost")).toHaveText("已完成", { timeout: 2_000 });
  }).toPass({ timeout: 30_000 });
  // 其他沒通過的項目照後端給的清單逐項看：都是提醒（不擋結帳），每一項的「去處理」都連到能處理它的頁面。
  // 這裡只點過去確認，不在這個情境處理：銀行對帳單之後才會涵蓋到月底、進貨單的供應商發票要等
  // 供應商開（補了會改變第 8 步的進項稅額）、傳票確認是下一步記帳士的工作。
  const month = await apiGet<MonthCloseOut>(api, `/api/v1/accounting/closing/${yyyymm(M)}`, w.company);
  const pendingSteps = month.steps.filter((s) => s.status !== "done");
  expect(pendingSteps.map((s) => [s.key, s.status, s.required, Boolean(s.ack)])).toEqual([
    ["bank", "warn", true, false],
    ["input_docs", "warn", false, false],
    ["review", "warn", false, false],
    ["close", "todo", true, false],
  ]);
  expect(month.ready).toBe(true);
  // 進項憑證直接開這個月所屬的營業稅期，看得到還沒有供應商發票的進貨單
  const vatCode = `${Number(M.slice(0, 4)) - 1911}${M.slice(5, 7)}`;
  const fixPages: Record<string, { page: string; url?: RegExp; shows?: string }> = {
    bank: { page: "page-bank" },
    input_docs: { page: "page-input-docs", url: new RegExp(`/erp/accounting/input-docs\\?vat_period=${vatCode}$`), shows: "input-missing" },
    review: { page: "page-review" },
  };
  for (const step of pendingSteps.filter((s) => s.fix)) {
    const target = fixPages[step.key];
    expect(target, `「${step.title}」的去處理`).toBeTruthy();
    await expect(page.getByTestId(`close-steps-status-${step.key}`)).toHaveText(step.status_label);
    await expect(page.getByTestId(`close-steps-reasons-${step.key}`)).toContainText(step.reasons![0].text);
    await page.getByTestId(`close-steps-fix-${step.key}`).click();
    await expect(page.getByTestId(target.page)).toBeVisible();
    if (target.url) await expect(page).toHaveURL(target.url);
    if (target.shows) await expect(page.getByTestId(target.shows)).toBeVisible();
    await open(page, `/erp/accounting/closing/${yyyymm(M)}`, "page-month-close");
  }
  // 沒有要勾「日後處理」的項目
  await expect(page.locator('[data-testid^="close-ack-"]')).toHaveCount(0);
  await expect(page.getByTestId("close-lock")).toBeEnabled();
  await page.getByTestId("close-lock").click();
  await expect(page.getByTestId("close-status")).toHaveText("已結帳");

  // 之後有人想補一張 M 月的進貨單
  const n = monthNo(M);
  await open(page, "/erp/purchasing/receipts/new", "page-pur_receipt");
  await pickOption(page.getByTestId("hdr-supplier_id"), w.supplierName);
  await page.getByTestId("hdr-doc_date").fill(day(28));
  await fillLine(page, 0, TEA, "10", "63");
  await page.getByTestId("line-warehouse-0").selectOption({ label: "總倉" });
  await page.getByTestId("doc-save").click();
  // 訊息請使用者聯絡結帳的人（這裡是老闆自己結的帳；記帳士結帳時是「請聯絡記帳士」）
  await expect(page.getByTestId("doc-error")).toContainText(`${n} 月已經結帳（老闆 林老闆，`);
  await expect(page.getByTestId("doc-error")).toContainText(`要補 ${n} 月的單據，請聯絡老闆重新開啟 ${n} 月`);
});

test("accounting › bookkeeper", async () => {
  const { page, account, context, api } = w.bookkeeper;
  const n = monthNo(M);
  // 記帳士登入（先清掉準備資料時 API 登入的工作階段），首頁的客戶清單列出待確認傳票、銀行未對、
  // 已結帳的月份與 401 截止日
  await context.clearCookies();
  await uiLogin(page, account);
  await api.me();
  await open(page, `/firm/${w.firmId}`, "page-firm-clients");
  const summary = page.getByTestId(`client-summary-${w.company}`);
  await expect(summary).toContainText(`${w.companyName}：待確認傳票 `);
  await expect(summary).toContainText("銀行未對 0");
  await expect(summary).toContainText(`${n} 月已結帳`);
  await expect(summary).toContainText(/401（[^）]+）[^，]+，\d+ 月 \d+ 日截止/);
  const pending = Number(/待確認傳票 (\d+)/.exec(await summary.innerText())?.[1]);
  expect(pending).toBeGreaterThan(0);

  // 點進去後整批確認 M 月的傳票
  await page.getByTestId(`client-open-${w.company}`).click();
  // 切換公司後會前往公司的首頁；等它出現再換頁，才不會被切換後的導頁蓋掉
  await expect(page.getByTestId("page-crm-production")).toBeVisible();
  await expect(page.getByTestId("company-switcher")).toContainText(w.companyName);
  await open(page, "/erp/accounting/review", "page-review");
  // 期別選單由後端給（讀到之前是月份輸入框）
  const period = page.locator('select[data-testid="review-period"]');
  await expect(period).toBeVisible();
  if ((await period.inputValue()) !== yyyymm(M)) {
    // 換期別後等這一期的清單讀回來，才開始數有幾組
    const loaded = page.waitForResponse((r) => r.request().method() === "GET" && r.url().includes(`/api/v1/accounting/review?period=${yyyymm(M)}`));
    await period.selectOption(yyyymm(M));
    await loaded;
  }
  const bulk = page.locator('[data-testid^="review-bulk-"]');
  await expect(bulk.first()).toBeVisible();
  // 每一輪等這一組從清單消失（不看上一輪留下的訊息），直到沒有可以整批確認的組
  for (let left = await bulk.count(); left > 0; left -= 1) {
    await bulk.first().click();
    await expect(bulk).toHaveCount(left - 1);
    await expect(page.getByTestId("review-ok")).toContainText(/已確認 \d+ 張/);
  }

  // 房租那張費用其實是修冷氣：按「調整」改成修繕費並填原因，系統產生沖回與更正傳票，原傳票保留
  await open(page, "/erp/accounting/vouchers", "page-acc-vouchers");
  await page.getByTestId("voucher-filter-q").fill("房租");
  await page.getByTestId("voucher-filter").locator('button[type="submit"]').click();
  const rentRow = page.locator('[data-testid^="voucher-row-"]', { hasText: "房租" }).first();
  await expect(rentRow).toBeVisible();
  await rentRow.getByRole("link").first().click();
  await expect(page.getByTestId("page-acc-voucher")).toBeVisible();
  const original = page.url();
  await page.getByTestId("voucher-action-adjust").click();
  const adjust = page.getByTestId("voucher-adjust");
  await expect(adjust).toBeVisible();
  const rows = adjust.locator('[data-testid^="adjust-lines-row-"]');
  const rentLine = rows.filter({ hasText: "租金支出" }).first();
  await expect(rentLine).toBeVisible();
  await rentLine.locator('[data-testid^="adjust-lines-pick-"]').click();
  const picker = adjust.getByTestId("adjust-lines-picker");
  await picker.getByTestId("adjust-lines-picker-q").fill("修繕費");
  await picker.locator("button", { hasText: "修繕費" }).first().click();
  await expect(rows.filter({ hasText: "修繕費" })).toHaveCount(1);
  const reason = "其實是修理冷氣，不是房租";
  await adjust.getByTestId("adjust-reason").fill(reason);
  await adjust.getByTestId("adjust-submit").click();
  await expect(page.getByTestId("voucher-adjust")).toHaveCount(0);
  await page.goto(original);
  // 誰、什麼時候（臺北時間的今天與時分）、原因
  const today = new Intl.DateTimeFormat("zh-TW", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit" }).format(Date.now());
  await expect(page.getByTestId("voucher-adjusted")).toHaveText(new RegExp(`^已調整：陳記帳士，${today} \\d{2}:\\d{2}，原因：${reason}$`));
  await expect(page.getByTestId("voucher-reversed-by")).toBeVisible();
});

/** 按下載按鈕，等瀏覽器下載完成，回傳檔名與內容。 */
async function download(page: Page, button: Locator): Promise<{ name: string; body: Buffer }> {
  const pending = page.waitForEvent("download");
  await button.click();
  const file = await pending;
  const path = await file.path();
  expect(path).toBeTruthy();
  const { readFile } = await import("node:fs/promises");
  return { name: file.suggestedFilename(), body: await readFile(path!) };
}

test("accounting › vat 401", async () => {
  const { page, api } = w.bookkeeper;
  // 契約：GET /vat-periods 回純陣列
  const list = await apiGet<{ period: string; period_label: string }[]>(api, "/api/v1/accounting/vat-periods", w.company);
  expect(Array.isArray(list), JSON.stringify(list)).toBe(true);
  const code = `${Number(M.slice(0, 4)) - 1911}${M.slice(5, 7)}`;
  expect(list.map((p) => p.period), JSON.stringify(list)).toContain(code);
  await open(page, `/erp/accounting/vat/${code}`, "page-vat");
  // 第 2 步：零售範本有電子發票模組（子專案 4），銷項由電子發票提供（這家公司還沒啟用，沒有開出的發票）
  await expect(page.getByTestId("vat-table-output")).toContainText("退回及折讓");
  await expect(page.getByTestId("vat-notice-output")).toHaveCount(0);
  // 準備：第一期要填上期留抵（沒有就是 0）
  const carry = page.getByTestId("vat-carry-in");
  if (await carry.count()) await carry.fill("0");
  await page.getByTestId("vat-prepare").click();
  await expect(page.getByTestId("vat-status")).not.toHaveText("尚未準備");
  // 第 3–5 步有數字：房租發票列入本期進項（稅額 1,000 元）、帳與發票的差異逐項說明、算出留抵
  await expect(page.getByTestId("vat-steps-step-input")).toContainText("得扣抵進項稅額 1,000 元");
  await expect(page.getByTestId("vat-table-input")).toContainText("20,000");
  await expect(page.getByTestId("vat-differences")).toContainText("銷項稅額");
  await expect(page.getByTestId("vat-difference-explanation").first()).not.toBeEmpty();
  await expect(page.getByTestId("vat-table-compute")).toContainText("得扣抵進項稅額合計");
  await expect(page.getByTestId("vat-table-compute")).toContainText("1,000");
  // 下載 401 申報書檔與進銷項媒體檔
  const files = page.getByTestId("vat-files");
  await expect(files).toBeVisible();
  for (const key of ["form401", "media"]) {
    const got = await download(page, files.getByTestId(`vat-file-${key}`));
    expect(got.body.length, `${key} ${got.name}`).toBeGreaterThan(0);
  }
  // 在國稅局系統申報後回來標記已申報，產生營業稅結轉傳票
  await page.getByTestId("vat-filed-on").fill(taipeiDay());
  await page.getByTestId("vat-mark-filed").click();
  await expect(page.getByTestId("vat-status")).toHaveText("已申報");
  await open(page, "/erp/accounting/vouchers", "page-acc-vouchers");
  await page.getByTestId("voucher-filter-q").fill("營業稅結轉");
  await page.getByTestId("voucher-filter").locator('button[type="submit"]').click();
  await expect(page.locator('[data-testid^="voucher-row-"]', { hasText: "營業稅結轉（401 已申報）" })).toHaveCount(1);
});

test("accounting › reports and exports", async () => {
  const { page } = w.owner;
  const month = M;
  // 試算表、損益表、資產負債表：借貸永遠平衡
  await open(page, "/erp/accounting/reports/trial-balance", "page-reports");
  await page.getByTestId("tb-from").fill(OPENING_MONTH);
  await page.getByTestId("tb-to").fill(month);
  await page.getByTestId("report-filters").locator('button[type="submit"]').click();
  await expect(page.getByTestId("report-table")).toBeVisible();
  await expect(page.getByTestId("report-table")).toContainText("應收帳款");
  await expect(page.getByTestId("report-unbalanced")).toHaveCount(0);
  await page.getByTestId("report-tab-income").click();
  await page.getByTestId("income-from").fill(month);
  await page.getByTestId("income-to").fill(month);
  await page.getByTestId("report-filters").locator('button[type="submit"]').click();
  await expect(page.getByTestId("report-table")).toContainText("營業收入");
  await page.getByTestId("report-tab-balance-sheet").click();
  await page.getByTestId("bs-as-of").fill(month);
  await page.getByTestId("report-filters").locator('button[type="submit"]').click();
  await expect(page.getByTestId("report-table")).toBeVisible();
  await expect(page.getByTestId("report-check-unbalanced")).toHaveCount(0);
  await expect(page.getByTestId("report-unbalanced")).toHaveCount(0);

  // 日記簿 Excel、傳票明細 CSV（給記帳士的軟體）
  await open(page, "/erp/accounting/books/journal", "page-books");
  await page.getByTestId("book-from").fill(OPENING_DAY);
  await page.getByTestId("book-to").fill(monthEnd(month));
  await page.getByTestId("report-filters").locator('button[type="submit"]').click();
  await expect(page.getByTestId("book-table")).toContainText(w.shipmentNo!);
  const journal = await download(page, page.getByTestId("book-xlsx"));
  expect(journal.name).toMatch(/\.xlsx$/);
  expect(journal.body.subarray(0, 2).toString()).toBe("PK");
  const csv = await download(page, page.getByTestId("book-vouchers-csv"));
  expect(csv.name).toMatch(/\.csv$/);
  expect(csv.body.toString("utf-8")).toContain(w.shipmentNo!);

  // 總分類帳 PDF（銀行存款）
  await page.getByTestId("book-tab-general").click();
  const picker = page.getByTestId("book-account");
  await picker.getByTestId("book-account-q").fill(BANK_NAME);
  await picker.locator("button", { hasText: BANK_NAME }).first().click();
  await page.getByTestId("book-from").fill(OPENING_DAY);
  await page.getByTestId("book-to").fill(monthEnd(month));
  await page.getByTestId("report-filters").locator('button[type="submit"]').click();
  await expect(page.getByTestId("book-table")).toBeVisible();
  const ledger = await download(page, page.getByTestId("book-pdf"));
  expect(ledger.name).toMatch(/\.pdf$/);
  expect(ledger.body.subarray(0, 5).toString()).toBe("%PDF-");
});
