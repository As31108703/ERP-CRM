import { readFile } from "node:fs/promises";
import { expect, test, type BrowserContext, type Page } from "@playwright/test";
import {
  accountByRole,
  chartOfAccounts,
  closeCost,
  createCompany,
  lockMonth,
  postVoucher,
  ProdApi,
  registerVerified,
  setOpeningDate,
  uniqueName,
} from "./production";

/**
 * 情境（子專案 3 §1 第 10 步）：年結。以 API 準備開帳日 2025-01-01、沒有期初餘額的零售公司，
 * 記 1 月營收與 6 月房租，逐月成本結算與月結 12 個月；之後在介面上於決算調整期（202513）記一張
 * 折舊調整傳票，跟著年結四步完成年結，下載年度封存包，年度封存清單顯示保存年限。
 * 對 `docker-compose.production.yaml` 起來的 frontend-prod（E2E_PROD_BASE_URL）執行。
 */

const FY = 2025;
const MONTHS = Array.from({ length: 12 }, (_, i) => `${FY}${String(i + 1).padStart(2, "0")}`);

interface World {
  context: BrowserContext;
  page: Page;
  api: ProdApi;
  company: string;
  companyName: string;
}

let w: World;

test.describe.configure({ mode: "serial", timeout: 300_000 });

test.beforeAll(async ({ browser }, info) => {
  const baseURL = info.project.use.baseURL as string;
  const context = await browser.newContext({ baseURL, locale: "zh-TW", timezoneId: "Asia/Taipei", acceptDownloads: true });
  const page = await context.newPage();
  const api = new ProdApi(context.request, baseURL);
  const account = await registerVerified(api, "acc-year", "周老闆");
  await api.login(account);
  const companyName = uniqueName("好年冬商行");
  const company = await createCompany(api, companyName);
  await setOpeningDate(api, company, `${FY}-01-01`);
  // 從開帳日開始記帳，沒有期初餘額
  await api.ok("POST", "/api/v1/accounting/opening/skip", {}, { company });
  const chart = await chartOfAccounts(api, company);
  await postVoucher(api, company, {
    voucher_date: `${FY}-01-15`,
    summary: "一月營收",
    lines: [
      { account_id: accountByRole(chart, "cash"), debit: 100000, credit: 0 },
      { account_id: accountByRole(chart, "sales_revenue"), debit: 0, credit: 100000 },
    ],
  });
  const rent = chart.find((a) => a.name === "租金支出" && a.code.startsWith("6"));
  expect(rent, "租金支出科目").toBeTruthy();
  await postVoucher(api, company, {
    voucher_date: `${FY}-06-10`,
    summary: "六月房租",
    lines: [
      { account_id: rent!.id, debit: 3000, credit: 0 },
      { account_id: accountByRole(chart, "cash"), debit: 0, credit: 3000 },
    ],
  });
  // 逐月成本結算與月結
  for (const month of MONTHS) {
    await closeCost(api, company, month);
    await lockMonth(api, company, month);
  }
  w = { context, page, api, company, companyName };
});

test.afterAll(async () => {
  await w?.context.close();
});

async function open(page: Page, path: string, testid: string): Promise<void> {
  await page.goto(`/#${path}`);
  await expect(page.getByTestId(testid)).toBeVisible();
}

/** 新增傳票的明細第 `i` 列：選科目（點代碼為 `code` 的選項）並填借或貸。 */
async function line(page: Page, i: number, search: string, code: string, side: "debit" | "credit", amount: string): Promise<void> {
  const editor = page.getByTestId("new-lines");
  if ((await editor.getByTestId(`new-lines-row-${i}`).count()) === 0) await editor.getByTestId("new-lines-add").click();
  await editor.getByTestId(`new-lines-pick-${i}`).click();
  const picker = editor.getByTestId("new-lines-picker");
  await picker.getByTestId("new-lines-picker-q").fill(search);
  await picker.getByTestId(`new-lines-picker-opt-${code}`).click();
  await editor.getByTestId(`new-lines-${side}-${i}`).fill(amount);
}

test("accounting year › adjustment voucher in period 13 and year close", async () => {
  const { page, api, company } = w;
  await open(page, `/erp/accounting/year-close/${FY}`, "page-year-close");
  await expect(page.getByTestId("year-steps-status-months")).toHaveText("已完成");
  // 決算調整：從年結步驟去記一張折舊（新增傳票頁帶 ?period=202513，日期固定是年度最後一天）
  await page.getByTestId("year-steps-fix-adjustments").click();
  await expect(page.getByTestId("page-acc-voucher")).toBeVisible();
  await expect(page).toHaveURL(new RegExp(`period=${FY}13`));
  await page.getByTestId("voucher-mode-entries").click();
  await expect(page.getByTestId("new-fixed-date")).toContainText(`${FY}-12-31`);
  await expect(page.getByTestId("new-date")).toHaveCount(0);
  await page.getByTestId("new-summary").fill("年底提列辦公設備折舊");
  const chart = await chartOfAccounts(api, company);
  const depreciation = chart.find((a) => a.id === accountByRole(chart, "depreciation"))!;
  const accumulated = chart.find((a) => a.name === "累計折舊—辦公設備")!;
  expect(accumulated, "累計折舊—辦公設備").toBeTruthy();
  await line(page, 0, depreciation.name, depreciation.code, "debit", "12000");
  await line(page, 1, accumulated.name, accumulated.code, "credit", "12000");
  await page.getByTestId("new-post").click();
  await expect(page.getByTestId("voucher-status")).toHaveText("已過帳");
  await expect(page.getByTestId("voucher-summary")).toContainText("年底提列辦公設備折舊");

  // 年結四步：月份都已結帳、決算調整、預覽結帳傳票、確認年結
  await open(page, `/erp/accounting/year-close/${FY}`, "page-year-close");
  for (const key of ["months", "adjustments", "preview", "confirm"]) await expect(page.getByTestId(`year-steps-step-${key}`)).toBeVisible();
  await expect(page.getByTestId("year-steps-status-adjustments")).not.toHaveText("要先處理");
  await expect(page.getByTestId("year-preview")).toContainText("折舊");
  await expect(page.getByTestId("year-close")).toBeEnabled();
  await page.getByTestId("year-close").click();
  await expect(page.getByTestId("year-status")).toHaveText("已年結", { timeout: 120_000 });

  // 下載年度封存包（zip）
  await expect(page.getByTestId("year-archive")).toBeVisible();
  const pending = page.waitForEvent("download");
  await page.getByTestId("year-archive-download").click();
  const file = await pending;
  expect(file.suggestedFilename()).toMatch(/\.zip$/);
  const body = await readFile((await file.path())!);
  expect(body.subarray(0, 2).toString()).toBe("PK");

  // 年度封存清單顯示保存年限
  await open(page, "/erp/accounting/archives", "page-archives");
  await expect(page.getByTestId(`archive-${FY}`)).toBeVisible();
  // 憑證保存至決算後 5 年、帳簿保存至 10 年的年底
  await expect(page.getByTestId(`archive-retention-${FY}`)).toContainText(/憑證保存至[^帳]*2030/);
  await expect(page.getByTestId(`archive-retention-${FY}`)).toContainText(/帳簿保存至.*2035/);
  await expect(page.getByTestId(`archive-download-${FY}`)).toBeVisible();
});
