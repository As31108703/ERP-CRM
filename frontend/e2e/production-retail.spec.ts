import { expect, test, type BrowserContext, type Locator, type Page } from "@playwright/test";
import {
  apiGet,
  createCompany,
  createCustomerId,
  itemIdsByBarcode,
  onHand,
  ProdApi,
  registerVerified,
  taipeiDay,
  uniqueName,
  warehouseIds,
} from "./production";

/**
 * 情境一（子專案 2）：零售公司一個月的進銷存。對 `docker-compose.production.yaml` 起來的
 * frontend-prod（E2E_PROD_BASE_URL）、backend-prod、worker-prod 與 Mailpit 執行。
 *
 * 八個步驟依序共用同一家公司（每次執行都用新的 email、公司名稱與統一編號），前一步失敗時後面的
 * 步驟跟著略過。帳號註冊與建立公司走 API（節省時間），業務操作都走介面。
 */

const TEA = "4710000001011";
const OOLONG = "4710000001028";
const YOGURT = "4710000001035";
const MISSING = "4710000000000";
const MISSING_NAME = "檸檬紅茶";
const LOT = "L2611A";

interface World {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  company: string;
  supplierName: string;
  customerName: string;
  items: Record<string, string>;
  houses: Record<string, string>;
  shipment?: string;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 240_000 });

test.beforeAll(async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, "retail", "王店長");
  await api.login(account);
  const company = await createCompany(api, uniqueName("好日子商行"));
  const customerName = uniqueName("大同公司");
  await createCustomerId(api, company, customerName);
  w = { context, page, api, company, supplierName: uniqueName("茶葉行"), customerName, items: {}, houses: {} };
});

test.afterAll(async () => {
  await w?.context.close();
});

/** 前往雜湊路由並等頁面出現。 */
async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

/** 單據頁的狀態徽章。 */
function status(page: Page): Locator {
  return page.getByTestId("doc-status");
}

/** 按單據的主要按鈕（後端的 next_action，例如「確認採購單」「過帳」），等狀態變成 `next`。 */
async function primary(page: Page, next: string): Promise<void> {
  const button = page.getByTestId("doc-primary");
  await expect(button).toBeEnabled();
  await button.click();
  await expect.poll(() => outcome(page)).toBe(next);
  await page.waitForLoadState("networkidle");
}

/** 單據頁目前的狀態；有錯誤訊息時是錯誤訊息（失敗時直接看到後端的說明）。 */
async function outcome(page: Page): Promise<string> {
  const err = page.getByTestId("doc-error");
  if (await err.count()) return `錯誤：${await err.innerText()}`;
  return (await status(page).innerText()).trim();
}

/** 按「儲存」並確認沒有錯誤、狀態是 `expected`。 */
async function save(page: Page, expected = "草稿"): Promise<void> {
  const written = page.waitForResponse((r) => ["POST", "PATCH"].includes(r.request().method()) && r.url().includes("/api/v1/"));
  await page.getByTestId("doc-save").click();
  await written;
  // 儲存後頁面會重新讀取單據（新的紀錄版本），等讀完再做下一個動作
  await page.waitForLoadState("networkidle");
  await expect.poll(() => outcome(page)).toBe(expected);
}

/** 庫存頁中某倉庫、某商品的在庫數量格。 */
function stockCell(page: Page, warehouse: string, item: string): Locator {
  return page.getByTestId("stock-row").filter({ hasText: warehouse }).filter({ hasText: item }).getByTestId("stock-on_hand");
}

/** 新增商品（介面）。 */
async function addItem(page: Page, item: { name: string; barcode: string; price: string; tax?: string; lot?: boolean }): Promise<void> {
  await page.getByTestId("item-create").click();
  const form = page.getByTestId("item-form");
  await form.getByTestId("item-field-name").fill(item.name);
  await form.getByTestId("item-field-sale_price").fill(item.price);
  await form.locator("summary", { hasText: "更多" }).click();
  await form.getByTestId("item-field-barcode").fill(item.barcode);
  if (item.tax) await form.getByTestId("item-field-tax_type").selectOption(item.tax);
  if (item.lot) await form.getByLabel("要管理批號與效期").check();
  await form.getByTestId("item-save").click();
  await expect(page.getByTestId("item-form")).toHaveCount(0);
  await expect(page.getByTestId("item-row").filter({ hasText: item.name })).toBeVisible();
}

/** 在明細編輯第 `i` 列填商品條碼、數量（與單價）；第 `i` 列還沒有時，在上一列最後一格按 Enter 新增。 */
async function fillLine(page: Page, i: number, barcode: string, qty: string, price?: string): Promise<void> {
  if ((await page.getByTestId(`line-item-${i}`).count()) === 0) {
    await page.getByTestId(price !== undefined ? `line-unit_price-${i - 1}` : `line-qty-${i - 1}`).press("Enter");
    await expect(page.getByTestId(`line-item-${i}`)).toBeVisible();
  }
  await page.getByTestId(`line-item-${i}`).fill(barcode);
  await page.getByTestId(`line-qty-${i}`).fill(qty);
  if (price !== undefined) await page.getByTestId(`line-unit_price-${i}`).fill(price);
}

test("retail › items warehouse supplier", async () => {
  const { page } = w;
  await open(page, "/erp/items", "page-items");
  await addItem(page, { name: "茉莉綠茶", barcode: TEA, price: "50" });
  await addItem(page, { name: "凍頂烏龍茶", barcode: OOLONG, price: "60", tax: "exempt" });
  await addItem(page, { name: "鮮乳優格", barcode: YOGURT, price: "45", lot: true });
  // 另有建立公司時就有的「運費」（服務或費用）
  await expect(page.getByTestId("item-row")).toHaveCount(4);

  // 建立公司時已有「總倉」；新增門市倉「中山店」
  await open(page, "/erp/warehouses", "page-warehouses");
  await expect(page.getByTestId("warehouse-row").filter({ hasText: "總倉" })).toBeVisible();
  await page.getByTestId("warehouse-create").click();
  await page.getByTestId("warehouse-field-name").fill("中山店");
  await page.getByTestId("warehouse-field-kind").selectOption("store");
  await page.getByTestId("warehouse-save").click();
  await expect(page.getByTestId("warehouse-row").filter({ hasText: "中山店" })).toBeVisible();

  // 新增供應商並填統一編號
  await open(page, "/erp/suppliers", "page-suppliers");
  await page.getByTestId("supplier-create").click();
  await page.getByTestId("supplier-field-name").fill(w.supplierName);
  await page.getByTestId("supplier-field-tax_id").fill("22099131");
  await page.getByTestId("supplier-save").click();
  await expect(page.getByTestId("supplier-error")).toHaveCount(0);
  await expect(page.getByTestId("supplier-row").filter({ hasText: w.supplierName })).toBeVisible();

  w.items = await itemIdsByBarcode(w.api, w.company);
  w.houses = await warehouseIds(w.api, w.company);
  expect(Object.keys(w.items).sort()).toEqual([TEA, OOLONG, YOGURT].sort());
  expect(Object.keys(w.houses).sort()).toEqual(["中山店", "總倉"].sort());
});

test("retail › purchase two receipts with lot", async () => {
  const { page } = w;
  await open(page, "/erp/purchasing/orders/new", "page-pur_order");
  await page.getByTestId("hdr-supplier_id").selectOption({ label: w.supplierName });
  await fillLine(page, 0, TEA, "20", "30");
  await fillLine(page, 1, OOLONG, "10", "40");
  await fillLine(page, 2, YOGURT, "12", "25");
  // 兩個倉庫：每一列都進總倉
  for (const i of [0, 1, 2]) await page.getByTestId(`line-warehouse-${i}`).selectOption({ label: "總倉" });
  await save(page);
  await primary(page, "已確認");

  // 第一次轉進貨：先收綠茶與烏龍茶（優格明天才到）
  await page.getByTestId("convert-receipt").click();
  await expect(page.getByTestId("page-pur_receipt")).toBeVisible();
  await expect(status(page)).toHaveText("草稿");
  await page.getByRole("button", { name: "刪除第 3 列" }).click();
  await save(page);
  await primary(page, "已過帳");

  // 第二次轉進貨：剩下的優格，填批號與有效期限
  await open(page, "/erp/purchasing/orders", "page-pur_order");
  await page.getByTestId("doc-row").first().locator("a").click();
  await expect(status(page)).toHaveText("部分進貨");
  await page.getByTestId("convert-receipt").click();
  await expect(page.getByTestId("page-pur_receipt")).toBeVisible();
  await expect(page.getByTestId("line-item-0")).toHaveValue(/鮮乳優格/);
  await page.getByTestId("line-lot-0").fill(LOT);
  await page.getByTestId("line-expiry-0").fill(taipeiDay(20));
  await save(page);
  await primary(page, "已過帳");

  const main = await onHand(w.api, w.company, w.houses["總倉"]);
  expect(main[w.items[TEA]]).toBe("20");
  expect(main[w.items[OOLONG]]).toBe("10");
  expect(main[w.items[YOGURT]]).toBe("12");
  const trace = await apiGet<{ lot: { lot_no: string; expiry_date: string | null } }>(w.api, `/api/v1/inventory/lots/trace?item_id=${w.items[YOGURT]}&lot_no=${LOT}`, w.company);
  expect(trace.lot.lot_no).toBe(LOT);
  expect(trace.lot.expiry_date).toBe(taipeiDay(20));
});

test("retail › transfer to store", async () => {
  const { page } = w;
  await open(page, "/erp/inventory/transfers/new", "page-inv_transfer");
  await page.getByTestId("hdr-from_warehouse_id").selectOption({ label: "總倉" });
  await page.getByTestId("hdr-to_warehouse_id").selectOption({ label: "中山店" });
  await fillLine(page, 0, TEA, "8");
  await fillLine(page, 1, OOLONG, "5");
  await save(page);
  await primary(page, "已過帳");

  const store = await onHand(w.api, w.company, w.houses["中山店"]);
  expect(store[w.items[TEA]]).toBe("8");
  expect(store[w.items[OOLONG]]).toBe("5");
  const main = await onHand(w.api, w.company, w.houses["總倉"]);
  expect(main[w.items[TEA]]).toBe("12");
});

test("retail › store sale import with missing barcode", async () => {
  const { page } = w;
  const day = taipeiDay();
  // 收銀機自己的欄位名稱：系統認不出來，第一次要點選每一欄是什麼
  const csv = ["交易日,條碼,件數,小計,收款", `${day},${TEA},3,150,現金`, `${day},${OOLONG},1,60,刷卡`, `${day},${MISSING},2,70,現金`].join("\r\n");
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
  await page.getByTestId("enum-payment-刷卡").selectOption({ label: "刷卡" });
  await page.getByTestId("import-map-save").click();

  // 預檢：找不到的條碼列出來，在問題旁直接建立商品
  await expect(page.getByTestId("import-review")).toBeVisible();
  await expect(page.getByTestId("import-summary")).toHaveText("可以匯入 2 列、有問題 1 列");
  const problem = page.getByTestId("import-problem-4");
  // 問題說明是後端的白話訊息，前端只加「第幾列（哪一欄）」
  await expect(problem).toContainText(`找不到「${MISSING}」這項商品`);
  await page.getByTestId("import-create-item-4").click();
  const form = page.getByTestId("import-item-form");
  await form.getByTestId("item-field-name").fill(MISSING_NAME);
  await form.getByTestId("item-field-sale_price").fill("35");
  await form.locator("summary", { hasText: "更多" }).click();
  await expect(form.getByTestId("item-field-barcode")).toHaveValue(MISSING);
  await form.getByTestId("item-save").click();
  // 建立後自動重新預檢：三列都能匯入（新商品門市沒有庫存，只是提醒）
  await expect(page.getByTestId("import-summary")).toHaveText("可以匯入 3 列、有問題 0 列");
  await expect(page.getByTestId("import-warnings")).toContainText(MISSING_NAME);
  await page.getByTestId("import-confirm").click();
  await expect(page.getByTestId("import-result")).toBeVisible();
  await expect(page.getByTestId("import-result")).toContainText("已建立 1 張門市銷售單");

  // 庫存頁：中山店的數量減少
  await open(page, "/erp/inventory/stock", "page-stock");
  await page.getByTestId("stock-warehouse").selectOption({ label: "中山店" });
  await expect(page.getByTestId("stock-row").filter({ hasText: "總倉" })).toHaveCount(0);
  await expect(stockCell(page, "中山店", "茉莉綠茶")).toHaveText("5");
  await expect(stockCell(page, "中山店", "凍頂烏龍茶")).toHaveText("4");
  await expect(stockCell(page, "中山店", MISSING_NAME)).toHaveText("-2");
});

test("retail › quote order partial shipments and return", async () => {
  const { page } = w;
  await open(page, "/erp/sales/quotes/new", "page-sal_quote");
  await page.getByTestId("hdr-customer_id").selectOption({ label: w.customerName });
  await page.getByTestId("hdr-valid_until").fill(taipeiDay(30));
  await fillLine(page, 0, TEA, "6", "48");
  await save(page);
  await primary(page, "已送出");
  await primary(page, "客戶已接受");

  // 轉訂單：前往新的訂單，選出貨倉庫後確認
  await page.getByTestId("doc-primary").click();
  await expect(page.getByTestId("page-sal_order")).toBeVisible();
  await expect(status(page)).toHaveText("草稿");
  await page.getByTestId("hdr-warehouse_id").selectOption({ label: "總倉" });
  await save(page);
  await primary(page, "已確認");
  const orderUrl = page.url();

  // 第一次出貨 4 個
  await page.getByTestId("convert-shipment").click();
  await expect(page.getByTestId("page-sal_shipment")).toBeVisible();
  await expect(page.getByTestId("line-qty-0")).toHaveValue("6");
  await page.getByTestId("line-qty-0").fill("4");
  await save(page);
  await primary(page, "已過帳");

  // 第二次出貨：剩下的 2 個
  await page.goto(orderUrl);
  await expect(status(page)).toHaveText("部分出貨");
  await page.getByTestId("convert-shipment").click();
  await expect(page.getByTestId("page-sal_shipment")).toBeVisible();
  await expect(page.getByTestId("line-qty-0")).toHaveValue("2");
  await primary(page, "已過帳");
  await page.goto(orderUrl);
  await expect(status(page)).toHaveText("已出貨");

  // 銷貨退回：最近一張出貨單退 1 個，放回庫存
  await open(page, "/erp/sales/shipments", "page-sal_shipment");
  await page.getByTestId("doc-row").first().locator("a").click();
  await expect(status(page)).toHaveText("已過帳");
  await page.getByTestId("convert-return").click();
  await expect(page.getByTestId("page-sal_return")).toBeVisible();
  await page.getByTestId("hdr-disposition").selectOption("restock");
  await page.getByTestId("line-qty-0").fill("1");
  await save(page);
  await primary(page, "已過帳");

  const main = await onHand(w.api, w.company, w.houses["總倉"]);
  // 12 − 4 − 2 + 1
  expect(main[w.items[TEA]]).toBe("7");
});

test("retail › count at store with loss 2 on mobile", async () => {
  const { page } = w;
  await page.setViewportSize({ width: 390, height: 844 });
  try {
    await open(page, "/erp/inventory/counts/new", "page-inv_count");
    await page.getByTestId("hdr-warehouse_id").selectOption({ label: "中山店" });
    await page.getByTestId("doc-save").click();
    await expect(page.getByTestId("count-cards")).toBeVisible();
    const cards = page.getByTestId("count-cards").locator("li");
    const tea = cards.filter({ hasText: "茉莉綠茶" });
    await expect(tea).toContainText("帳面 5");
    const input = tea.locator("input");
    await input.fill("3");
    await input.press("Tab");
    await expect(tea).toContainText("少 2");
    await primary(page, "已過帳");
    await expect(tea).toContainText("實盤 3");

    // 不能左右捲動
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(overflow).toBeLessThanOrEqual(0);

    // 庫存與帳面一致
    await open(page, "/erp/inventory/stock", "page-stock");
    await page.getByTestId("stock-warehouse").selectOption({ label: "中山店" });
    await expect(stockCell(page, "中山店", "茉莉綠茶")).toHaveText("3");
    const store = await onHand(w.api, w.company, w.houses["中山店"]);
    expect(store[w.items[TEA]]).toBe("3");
    const scroll = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    expect(scroll).toBeLessThanOrEqual(0);
  } finally {
    await page.setViewportSize({ width: 1280, height: 720 });
  }
});

test("retail › month end cost close", async () => {
  const { page } = w;
  const month = taipeiDay().slice(0, 7).replace("-", "");
  await open(page, "/erp/costing/close", "page-cost-close");
  await page.getByTestId(`start-${month}`).click();
  await expect(page.getByTestId("cost-wizard")).toBeVisible();
  // 檢查：門市先賣掉了還沒進貨的檸檬紅茶（負庫存），要先補進貨才能結算
  await expect(page.getByTestId("check-negative")).toContainText(MISSING_NAME);
  await expect(page.getByTestId("cost-next")).toBeDisabled();
  await open(page, "/erp/purchasing/receipts/new", "page-pur_receipt");
  await page.getByTestId("hdr-supplier_id").selectOption({ label: w.supplierName });
  await fillLine(page, 0, MISSING, "6", "20");
  await page.getByTestId("line-warehouse-0").selectOption({ label: "中山店" });
  await save(page);
  await primary(page, "已過帳");
  await open(page, "/erp/costing/close", "page-cost-close");
  await page.getByTestId(`start-${month}`).click();
  await expect(page.getByTestId("check-ok").or(page.getByTestId("check-drafts"))).toBeVisible();
  await expect(page.getByTestId("check-negative")).toHaveCount(0);
  // 這個月沒有草稿也沒有負庫存以外的問題時直接下一步；有草稿時勾選「日後再處理」
  if (await page.getByTestId("ack-drafts").isVisible()) await page.getByTestId("ack-drafts").check();
  await page.getByTestId("cost-next").click();
  const preview = page.getByTestId("preview-table");
  await expect(preview).toBeVisible();
  for (const barcode of [TEA, OOLONG, YOGURT]) {
    const row = page.getByTestId(`preview-row-${w.items[barcode]}`);
    await expect(row).toBeVisible();
    // 平均成本、出庫（銷貨成本）與期末金額都有金額
    await expect(row.locator("td").nth(3)).toContainText("NT$");
    await expect(row.locator("td").nth(4)).toContainText("NT$");
    await expect(row.locator("td").nth(5)).toContainText("NT$");
  }
  // 綠茶：進 20 個、含稅單價 30 元（供應商預設單價含稅），平均成本是未稅的 28 元多
  await expect(page.getByTestId(`preview-row-${w.items[TEA]}`).locator("td").nth(3)).toHaveText(/^NT\$ 28\.\d+$/);
  await page.getByTestId("cost-next").click();
  await expect(page.getByTestId("confirm-text")).toBeVisible();
  await page.getByTestId("cost-confirm").click();
  await expect(page.getByTestId("cost-done")).toBeVisible();
  await expect(page.getByTestId("period-row").filter({ hasText: "已結算" })).toHaveCount(1);
});

test("retail › events list", async () => {
  const { page } = w;
  await open(page, "/erp/events", "page-events");
  await expect(page.getByTestId("events-table")).toBeVisible();
  const row = (kind: string) => page.getByTestId("event-row").filter({ has: page.getByTestId("event-type").getByText(kind, { exact: true }) }).first();
  for (const kind of ["purchasing.receipt_posted", "sales.shipment_posted", "sales.return_posted", "retail.store_sale_posted", "cost.period_closed"]) {
    await expect(row(kind), `會計事件 ${kind}`).toBeVisible();
    await expect(row(kind).getByTestId("event-amount"), `會計事件 ${kind} 的金額`).toContainText("NT$");
  }
  // 盤點（盤虧）只記數量；金額在成本結算時才算得出來，記在成本結算的事件裡
  await expect(row("inventory.adjustment_posted"), "會計事件 inventory.adjustment_posted").toBeVisible();
  await expect(row("cost.period_closed").getByTestId("event-amount")).toContainText("銷貨成本");
});
