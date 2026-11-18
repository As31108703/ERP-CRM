import { expect, test, type BrowserContext, type Locator, type Page } from "@playwright/test";
import {
  apiGet,
  createCompany,
  createCustomerId,
  createSupplierId,
  invoiceRequests,
  itemIdsByCode,
  onHand,
  ProdApi,
  registerVerified,
  uniqueName,
  warehouseIds,
  workOrders,
  type WorkOrderRow,
} from "./production";

/**
 * 情境二（子專案 2 第二段）：製造公司一個月的生產。對 `docker-compose.production.yaml` 起來的
 * frontend-prod（E2E_PROD_BASE_URL）、backend-prod、worker-prod 與 Mailpit 執行。
 *
 * 七個步驟依序共用同一家公司（每次執行都用新的 email、公司名稱與統一編號），前一步失敗時後面的
 * 步驟跟著略過。帳號註冊、建立公司、客戶與兩家供應商走 API，業務操作都走介面。
 * 結算之後這個月的單據就不能再過帳，所以「出貨」排在「成本結算」之前。
 *
 * 商品與 BOM（兩階）：
 * - 置物架 F01（製成品）= 焊接框架 S01 × 1 + 鋼料 X01 × 1 公斤，都倒扣；
 * - 焊接框架 S01（半成品）= 鋼料 X01 × 2.5 公斤，不倒扣（要領料）；
 * - 電鍍件 P01（半成品，委外加工）= 鋼料 X01 × 0.5 公斤，委外工單一律倒扣。
 * 鋼料安全存量 5 公斤：訂單 10 個置物架 → MRP 建議買 25 + 10 + 5 = 40 公斤，
 * 生產用掉 35 公斤，剩下 5 公斤其中 2 公斤發到協力廠做 4 個電鍍件。
 */

const STEEL = "X01";
const FRAME = "S01";
const PLATED = "P01";
const SHELF = "F01";
const SUBCONTRACT_HOUSE = (supplier: string) => `${supplier}（委外）`;

interface World {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  company: string;
  steelSupplier: string;
  plater: string;
  customerName: string;
  items: Record<string, string>;
  houses: Record<string, string>;
  order?: string;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 300_000 });

test.beforeAll(async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei" });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, "mfg", "林廠長");
  await api.login(account);
  const company = await createCompany(api, uniqueName("好鋼工業"), undefined, "manufacturing");
  const customerName = uniqueName("家具行");
  await createCustomerId(api, company, customerName);
  const steelSupplier = uniqueName("鋼材行");
  const plater = uniqueName("精工電鍍");
  await createSupplierId(api, company, steelSupplier);
  await createSupplierId(api, company, plater);
  w = { context, page, api, company, steelSupplier, plater, customerName, items: {}, houses: {} };
});

test.afterAll(async () => {
  await w?.context.close();
});

/** 前往雜湊路由並等頁面出現。 */
async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

function status(page: Page): Locator {
  return page.getByTestId("doc-status");
}

/** 單據頁目前的狀態；有錯誤訊息時是錯誤訊息（失敗時直接看到後端的說明）。 */
async function outcome(page: Page): Promise<string> {
  const err = page.getByTestId("doc-error");
  if (await err.count()) return `錯誤：${await err.innerText()}`;
  return (await status(page).innerText()).trim();
}

/** 按單據的主要按鈕（後端的 next_action），等狀態變成 `next`。 */
async function primary(page: Page, next: string): Promise<void> {
  const button = page.getByTestId("doc-primary");
  await expect(button).toBeEnabled();
  await button.click();
  // 狀態要等動作後重新讀取單據才會變，等到了就表示讀取完成
  await expect.poll(() => outcome(page)).toBe(next);
}

/** 讀取單一單據的請求（`/api/v1/.../{uuid}`）。 */
const DOC_GET = /^\/api\/v1\/.+\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

/** 按「儲存」並確認沒有錯誤、狀態是 `expected`。 */
async function save(page: Page, expected = "草稿"): Promise<void> {
  const written = page.waitForResponse((r) => ["POST", "PATCH"].includes(r.request().method()) && r.url().includes("/api/v1/"), { timeout: 15_000 }).catch(() => null);
  const reloaded = page.waitForResponse((r) => r.request().method() === "GET" && DOC_GET.test(new URL(r.url()).pathname), { timeout: 15_000 }).catch(() => null);
  await page.getByTestId("doc-save").click();
  // 前端檢查擋下時不會送出請求：直接以畫面上的錯誤訊息失敗；有送出時等存檔後重新讀取單據
  if ((await written) === null) expect(await outcome(page)).toBe(expected);
  else await reloaded;
  await expect.poll(() => outcome(page)).toBe(expected);
}

/** 在明細編輯第 `i` 列填商品編號、數量與單價。 */
async function fillLine(page: Page, i: number, code: string, qty: string, price?: string): Promise<void> {
  if ((await page.getByTestId(`line-item-${i}`).count()) === 0) {
    await page.getByTestId(price !== undefined ? `line-unit_price-${i - 1}` : `line-qty-${i - 1}`).press("Enter");
    await expect(page.getByTestId(`line-item-${i}`)).toBeVisible();
  }
  await page.getByTestId(`line-item-${i}`).fill(code);
  await page.getByTestId(`line-qty-${i}`).fill(qty);
  if (price !== undefined) await page.getByTestId(`line-unit_price-${i}`).fill(price);
}

interface NewItem {
  code: string;
  name: string;
  type: string;
  unit?: string;
  price?: string;
  replenish: string;
  supplier?: string;
  safety?: string;
  fraction?: boolean;
}

/** 新增商品（介面）：種類、補貨方式、預設供應商與安全存量都在表單上選。 */
async function addItem(page: Page, item: NewItem): Promise<void> {
  await page.getByTestId("item-create").click();
  const form = page.getByTestId("item-form");
  await form.getByTestId("item-field-name").fill(item.name);
  await form.getByTestId("item-field-item_type").selectOption({ label: item.type });
  if (item.unit) await form.getByTestId("item-field-stock_unit").fill(item.unit);
  if (item.price) await form.getByTestId("item-field-sale_price").fill(item.price);
  await form.locator("summary", { hasText: "更多" }).click();
  await form.getByTestId("item-field-code").fill(item.code);
  await form.getByTestId("item-field-replenish").selectOption({ label: item.replenish });
  if (item.supplier) {
    const picker = form.getByTestId("item-field-default_supplier_id");
    await expect(picker.locator("option", { hasText: item.supplier })).toHaveCount(1);
    await picker.selectOption({ label: item.supplier });
  }
  if (item.safety) await form.getByTestId("item-field-safety_stock").fill(item.safety);
  if (item.fraction) await form.getByLabel("數量可以有小數（例如公斤）").check();
  await form.getByTestId("item-save").click();
  await expect(page.getByTestId("item-form")).toHaveCount(0);
  await expect(page.getByTestId("item-row").filter({ hasText: item.name })).toBeVisible();
}

/** 建立並啟用 BOM（介面）：主件以編號按 Enter 選取，元件以編號輸入。 */
async function addBom(page: Page, parent: string, lines: { code: string; qty: string; backflush: boolean }[]): Promise<void> {
  await open(page, "/erp/manufacturing/boms/new", "page-mfg-bom");
  const picker = page.getByTestId("picker-input");
  await picker.fill(parent);
  await picker.press("Enter");
  await expect(page.getByTestId("picker-error")).toHaveCount(0);
  for (const [i, l] of lines.entries()) {
    if (i > 0) await page.getByTestId("bom-line-add").click();
    await page.getByTestId(`bom-line-item-${i}`).fill(l.code);
    await page.getByTestId(`bom-line-qty-${i}`).fill(l.qty);
    await page.getByTestId(`bom-line-backflush-${i}`).setChecked(l.backflush);
  }
  await page.getByTestId("bom-save").click();
  await expect(page.getByTestId("bom-error")).toHaveCount(0);
  await expect(page.getByTestId("bom-status")).toHaveText("草稿");
  await page.getByTestId("bom-primary").click();
  await expect(page.getByTestId("bom-status")).toHaveText("使用中");
}

/** 由工單建立下游單據（領料、發料到協力廠、完工入庫）：後端給的第一個動作是主要按鈕，其他是一般按鈕。 */
async function createFrom(page: Page, kind: "mfg_issue" | "mfg_fg_receipt"): Promise<void> {
  const other = page.getByTestId(`create-${kind}`);
  await (await other.count() ? other : page.getByTestId("doc-primary")).click();
  await expect(page.getByTestId(`page-${kind}`)).toBeVisible();
  await expect(status(page)).toHaveText("草稿");
}

/** 開啟工單清單中主件名稱相符的那一張。 */
async function openWorkOrder(page: Page, itemName: string): Promise<void> {
  await open(page, "/erp/manufacturing/work-orders", "page-mfg_work_order");
  await page.getByTestId("doc-row").filter({ hasText: itemName }).first().locator("a").first().click();
  await expect(page.getByTestId("doc-mfg_work_order")).toBeVisible();
}

/** 庫存頁中某倉庫的列。 */
async function stockRows(page: Page, warehouse: string): Promise<Locator> {
  await open(page, "/erp/inventory/stock", "page-stock");
  const loaded = page.waitForResponse((r) => r.url().includes("/api/v1/inventory/balances") && r.url().includes("warehouse_id="));
  await page.getByTestId("stock-warehouse").selectOption({ label: warehouse });
  // 換倉庫後等這個倉庫的庫存讀回來，而且總倉的列已經消失
  await loaded;
  await expect(page.getByTestId("stock-row").filter({ hasText: "總倉" })).toHaveCount(0);
  return page.getByTestId("stock-row");
}

async function workOrderOf(code: string): Promise<WorkOrderRow> {
  const list = await workOrders(w.api, w.company);
  const found = list.find((o) => o.item_id === w.items[code]);
  expect(found, `工單 ${code}`).toBeTruthy();
  return found as WorkOrderRow;
}

test("manufacturing › items and two-level bom", async () => {
  const { page } = w;
  await open(page, "/erp/items", "page-items");
  await addItem(page, { code: STEEL, name: "鋼料", type: "原物料", unit: "公斤", replenish: "外購", supplier: w.steelSupplier, safety: "5", fraction: true });
  await addItem(page, { code: FRAME, name: "焊接框架", type: "半成品", replenish: "自製" });
  await addItem(page, { code: PLATED, name: "電鍍件", type: "半成品", replenish: "委外加工", supplier: w.plater });
  await addItem(page, { code: SHELF, name: "置物架", type: "製成品", price: "1200", replenish: "自製" });
  w.items = await itemIdsByCode(w.api, w.company);
  for (const code of [STEEL, FRAME, PLATED, SHELF]) expect(w.items[code], `商品 ${code}`).toBeTruthy();

  await addBom(page, FRAME, [{ code: STEEL, qty: "2.5", backflush: false }]);
  await addBom(page, SHELF, [
    { code: FRAME, qty: "1", backflush: true },
    { code: STEEL, qty: "1", backflush: true },
  ]);
  await addBom(page, PLATED, [{ code: STEEL, qty: "0.5", backflush: true }]);

  // 展開頁：置物架 10 個 → 焊接框架 10 個 → 鋼料 25 公斤（三層），另有直接用的鋼料 10 公斤
  await open(page, `/erp/manufacturing/explode?item_id=${w.items[SHELF]}&qty=10`, "page-mfg-explode");
  const nodes = page.getByTestId("explode-node");
  await expect(nodes).toHaveCount(4);
  // 以品項文字找列（不依賴排序），再以縮排確認階層
  const shelf = nodes.filter({ hasText: `${SHELF} 置物架` });
  const frame = nodes.filter({ hasText: `${FRAME} 焊接框架` });
  const deepSteel = nodes.filter({ hasText: `${STEEL} 鋼料` }).filter({ hasText: "25 公斤" });
  for (const [name, row] of [["置物架", shelf], ["焊接框架", frame], ["第三層的鋼料 25 公斤", deepSteel]] as const) await expect(row, name).toHaveCount(1);
  const depth = (row: Locator) => row.locator("td").first().evaluate((td) => parseInt(getComputedStyle(td).paddingLeft, 10));
  expect(await depth(deepSteel), "鋼料在焊接框架之下").toBeGreaterThan(await depth(frame));
  expect(await depth(frame), "焊接框架在置物架之下").toBeGreaterThan(await depth(shelf));
  await expect(page.getByTestId("explode-totals")).toContainText("35 公斤");

  w.houses = await warehouseIds(w.api, w.company);
});

test("manufacturing › order then mrp convert", async () => {
  const { page } = w;
  await open(page, "/erp/sales/orders/new", "page-sal_order");
  await page.getByTestId("hdr-customer_id").selectOption({ label: w.customerName });
  await fillLine(page, 0, SHELF, "10", "1200");
  await save(page);
  await primary(page, "已確認");
  w.order = page.url();

  await open(page, "/erp/manufacturing/mrp", "page-mrp");
  await page.getByTestId("mrp-run").click();
  // 以列上的商品（編號 名稱）找建議；說明句子裡也可能提到其他商品
  const line = (card: string, code: string, name: string) =>
    page.getByTestId(`mrp-card-${card}`).locator("li").filter({ has: page.locator(".ppage__name", { hasText: `${code} ${name}` }) });
  await expect(line("buy", STEEL, "鋼料")).toContainText("40 公斤");
  await expect(line("make", FRAME, "焊接框架")).toContainText("10");
  await expect(line("make", SHELF, "置物架")).toContainText("10");
  // 說明是後端的白話句子
  await expect(line("make", SHELF, "置物架").getByTestId("mrp-reason")).toContainText("10");

  await page.getByTestId("mrp-pick-all").click();
  await expect(page.getByTestId("mrp-convert")).toContainText("3 項");
  await page.getByTestId("mrp-convert").click();
  await expect(page.getByTestId("mrp-done")).toBeVisible();
  await expect(page.getByTestId("mrp-converted")).toHaveCount(3);

  // 採購單草稿（鋼材行、鋼料 40 公斤）與兩張工單草稿
  const orders = await apiGet<{ items: { status: string; party_name: string | null }[] }>(w.api, "/api/v1/purchasing/orders?limit=50", w.company);
  expect(orders.items.map((o) => [o.status, o.party_name])).toEqual([["draft", w.steelSupplier]]);
  const wos = await workOrders(w.api, w.company);
  expect(wos.map((o) => [o.item_id, o.status, o.planned_qty]).sort()).toEqual(
    [
      [w.items[FRAME], "draft", "10"],
      [w.items[SHELF], "draft", "10"],
    ].sort(),
  );
});

test("manufacturing › receive then semi and finished work orders", async () => {
  const { page } = w;
  // 確認採購單（填進價）→ 轉進貨並確認
  await open(page, "/erp/purchasing/orders", "page-pur_order");
  const orderRows = page.getByTestId("doc-row").filter({ hasText: w.steelSupplier });
  await expect(orderRows, "MRP 轉出的鋼材行採購單只有一張").toHaveCount(1);
  await orderRows.locator("a").first().click();
  await expect(status(page)).toHaveText("草稿");
  await expect(page.getByTestId("line-qty-0")).toHaveValue("40");
  await page.getByTestId("line-unit_price-0").fill("50");
  await save(page);
  await primary(page, "已確認");
  await page.getByTestId("convert-receipt").click();
  await expect(page.getByTestId("page-pur_receipt")).toBeVisible();
  await expect(status(page)).toHaveText("草稿");
  await primary(page, "已過帳");
  expect((await onHand(w.api, w.company, w.houses["總倉"]))[w.items[STEEL]]).toBe("40");

  // 半成品工單：下達 → 領料 25 公斤 → 完工入庫 10 個（工時 6 小時）
  await openWorkOrder(page, "焊接框架");
  await primary(page, "已下達");
  await createFrom(page, "mfg_issue");
  await expect(page.getByTestId("mline-qty-0")).toHaveValue("25");
  await primary(page, "已過帳");
  await openWorkOrder(page, "焊接框架");
  await expect(page.getByTestId("mat-issued-0")).toHaveText("25");
  await createFrom(page, "mfg_fg_receipt");
  await expect(page.getByTestId("hdr-qty")).toHaveValue("10");
  await page.getByTestId("hdr-labor_hours").fill("6");
  await save(page);
  await primary(page, "已過帳");
  expect((await workOrderOf(FRAME)).status).toBe("completed");

  // 成品工單：下達 → 完工入庫 10 個（工時 4 小時），焊接框架與鋼料自動倒扣
  await openWorkOrder(page, "置物架");
  await primary(page, "已下達");
  await createFrom(page, "mfg_fg_receipt");
  await expect(page.getByTestId("hdr-qty")).toHaveValue("10");
  await page.getByTestId("hdr-labor_hours").fill("4");
  await save(page);
  await primary(page, "已過帳");
  const backflush = page.getByTestId("fg-backflush");
  await expect(backflush.locator("tr", { hasText: "焊接框架" })).toContainText("10");
  await expect(backflush.locator("tr", { hasText: "鋼料" })).toContainText("10 公斤");
  await openWorkOrder(page, "置物架");
  await expect(status(page)).toHaveText("已完工");

  const main = await onHand(w.api, w.company, w.houses["總倉"]);
  expect(main[w.items[SHELF]]).toBe("10");
  expect(main[w.items[STEEL]]).toBe("5");
  expect(main[w.items[FRAME]]).toBeUndefined();
});

test("manufacturing › subcontract lite", async () => {
  const { page } = w;
  // 電鍍件的補貨方式是委外加工：開委外工單，加工單價 125 元
  await open(page, "/erp/manufacturing/work-orders/new", "page-mfg_work_order");
  const picker = page.getByTestId("picker-input");
  await picker.fill(PLATED);
  await picker.press("Enter");
  await page.getByTestId("hdr-planned_qty").fill("4");
  // 補貨方式是委外加工的主件：選了之後自動勾選「委外加工」
  await expect(page.getByTestId("hdr-subcontract")).toBeChecked();
  const supplier = page.getByTestId("hdr-supplier_id");
  await expect(supplier.locator("option", { hasText: w.plater })).toHaveCount(1);
  await supplier.selectOption({ label: w.plater });
  await page.getByTestId("hdr-subcontract_unit_price_minor").fill("125");
  await save(page);
  await primary(page, "已下達");

  // 發料到協力廠：鋼料 2 公斤移到「精工電鍍（委外）」倉
  await createFrom(page, "mfg_issue");
  await expect(page.getByTestId("mline-qty-0")).toHaveValue("2");
  await primary(page, "已過帳");
  const house = SUBCONTRACT_HOUSE(w.plater);
  let rows = await stockRows(page, house);
  await expect(rows.filter({ hasText: house }).filter({ hasText: "鋼料" }).getByTestId("stock-on_hand")).toHaveText("2");

  // 協力廠交貨：完工入庫 4 個，填加工費 500 元與發票號碼；倒扣協力廠倉的鋼料
  await openWorkOrder(page, "電鍍件");
  await createFrom(page, "mfg_fg_receipt");
  await expect(page.getByTestId("hdr-qty")).toHaveValue("4");
  await expect(page.getByTestId("fg-subcontract")).toBeVisible();
  await page.getByTestId("fg-fee-net").fill("500");
  await page.getByTestId("fg-invoice-no").fill("AB12345678");
  await save(page);
  await primary(page, "已過帳");
  await expect(page.getByTestId("fg-fee-total")).toContainText("合計 525 元");

  rows = await stockRows(page, house);
  await expect(rows).toHaveCount(0);
  w.houses = await warehouseIds(w.api, w.company);
  const sub = await onHand(w.api, w.company, w.houses[house]);
  expect(sub[w.items[STEEL]]).toBeUndefined();
  expect((await onHand(w.api, w.company, w.houses["總倉"]))[w.items[PLATED]]).toBe("4");
  expect((await workOrderOf(PLATED)).status).toBe("completed");
});

test("manufacturing › ship to customer", async () => {
  const { page } = w;
  await page.goto(w.order as string);
  await expect(status(page)).toHaveText("已確認");
  await page.getByTestId("convert-shipment").click();
  await expect(page.getByTestId("page-sal_shipment")).toBeVisible();
  await expect(page.getByTestId("line-qty-0")).toHaveValue("10");
  await primary(page, "已過帳");
  const shipment = decodeURIComponent(new URL(page.url()).hash.split("/").pop() ?? "");
  // 製造範本有電子發票模組（子專案 4）：發票請求由電子發票收下（accepted），啟用電子發票前發票先留著
  const accepted = await invoiceRequests(w.api, w.company, "accepted");
  expect(accepted.some((r) => r.source_kind === "shipment" && r.source_id === shipment), "出貨單的發票請求已由電子發票收下").toBeTruthy();
  expect((await onHand(w.api, w.company, w.houses["總倉"]))[w.items[SHELF]]).toBeUndefined();
});

test("manufacturing › month end with labor and overhead", async () => {
  const { page } = w;
  // 結算月份取自已過帳的完工入庫單（不是執行當下的日期，避免跨月執行時對不上）
  const receipts = await apiGet<{ items: { doc_date: string; status: string }[] }>(w.api, "/api/v1/manufacturing/fg-receipts?limit=200", w.company);
  const months = [...new Set(receipts.items.filter((r) => r.status === "posted").map((r) => r.doc_date.slice(0, 7).replace("-", "")))];
  expect(months, "完工入庫單都在同一個月").toHaveLength(1);
  const month = months[0];
  await open(page, "/erp/costing/close", "page-cost-close");
  await page.getByTestId(`start-${month}`).click();
  await expect(page.getByTestId("cost-wizard")).toBeVisible();
  await expect(page.getByTestId("check-ok").or(page.getByTestId("check-drafts"))).toBeVisible();
  await expect(page.getByTestId("check-fee-missing")).toHaveCount(0);
  if (await page.getByTestId("ack-drafts").isVisible()) await page.getByTestId("ack-drafts").check();
  await page.getByTestId("cost-next").click();

  // 第 2 步：本月的直接人工 800 元、製造費用 400 元
  await expect(page.getByTestId("conversion-step")).toBeVisible();
  await page.getByTestId("conversion-labor").fill("800");
  await page.getByTestId("conversion-overhead").fill("400");
  await page.getByTestId("cost-next").click();

  // 預覽：每張工單的料、工、費、委外。工費依工時分攤（焊接框架 6 小時、置物架 4 小時）
  await expect(page.getByTestId("wo-cost-table")).toBeVisible();
  const frame = page.getByTestId(`wo-cost-row-${(await workOrderOf(FRAME)).id}`);
  const shelf = page.getByTestId(`wo-cost-row-${(await workOrderOf(SHELF)).id}`);
  const plated = page.getByTestId(`wo-cost-row-${(await workOrderOf(PLATED)).id}`);
  await expect(frame.getByTestId("wo-cost-in-labor")).toHaveText("NT$ 480.00");
  await expect(frame.getByTestId("wo-cost-in-overhead")).toHaveText("NT$ 240.00");
  await expect(shelf.getByTestId("wo-cost-in-labor")).toHaveText("NT$ 320.00");
  await expect(shelf.getByTestId("wo-cost-in-overhead")).toHaveText("NT$ 160.00");
  await expect(plated.getByTestId("wo-cost-in-subcontract")).toHaveText("NT$ 500.00");
  for (const row of [frame, shelf, plated]) {
    await expect(row.getByTestId("wo-cost-in-material")).toContainText("NT$");
    // 三張工單都完工了：本月投入全部轉出，沒有留在在製品
    await expect(row.getByTestId("wo-cost-end")).toHaveText("NT$ 0.00");
  }
  await expect(frame.getByTestId("wo-cost-in-material")).not.toHaveText("NT$ 0.00");

  await page.getByTestId("cost-next").click();
  await expect(page.getByTestId("confirm-text")).toContainText("直接人工 800 元、製造費用 400 元");
  await page.getByTestId("cost-confirm").click();
  await expect(page.getByTestId("cost-done")).toBeVisible();
  await expect(page.getByTestId("period-row").filter({ hasText: "已結算" })).toHaveCount(1);

  // 在製品明細帳：本月三張工單
  await open(page, "/erp/manufacturing/wip-ledger", "page-wip-ledger");
  const label = `${month.slice(0, 4)} 年 ${Number(month.slice(4))} 月`;
  await expect(page.getByTestId("wip-row").filter({ hasText: label })).toHaveCount(3);
});

test("manufacturing › events list", async () => {
  const { page } = w;
  await open(page, "/erp/events", "page-events");
  await expect(page.getByTestId("events-table")).toBeVisible();
  const row = (kind: string) => page.getByTestId("event-row").filter({ has: page.getByTestId("event-type").getByText(kind, { exact: true }) }).first();
  for (const kind of ["purchasing.receipt_posted", "purchasing.subcontract_fee_posted", "sales.shipment_posted", "cost.period_closed"]) {
    await expect(row(kind), `會計事件 ${kind}`).toBeVisible();
  }
  await expect(row("purchasing.subcontract_fee_posted").getByTestId("event-amount")).toContainText("NT$");
});
