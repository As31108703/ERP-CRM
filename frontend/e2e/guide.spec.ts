import { expect, test, type Locator, type Page } from "@playwright/test";
import { buildWorkspace, skipGuide } from "./workspace";

/**
 * 新手引導與字級：對真實系統執行。初學者照提示列一路走，
 * 每一步都在一般操作頁面上自己填表單，不呼叫 API、不依賴種子資料自動完成。
 */

const BUYER = "引導練習買家";
const PRODUCT = "示範陶瓷杯"; // 零售範本的種子商品

function guideHome(page: Page): Locator {
  return page.getByTestId("guide-home");
}

/** 送出目前對話框並等它關閉。 */
async function submit(page: Page, label: string): Promise<void> {
  await page.getByRole("dialog").getByRole("button", { name: label, exact: true }).click();
  await expect(page.getByRole("dialog")).toHaveCount(0);
}

function card(page: Page, kind: string, title: string | RegExp): Locator {
  return page.locator(`article[data-kind=${kind}]`).filter({ has: page.locator(".rcard__title", { hasText: title }) });
}

/** 提示列顯示目前步驟，左側欄的目前步驟（aria-current=step）是同一步。 */
async function expectCurrent(page: Page, n: number, m: number, title: string): Promise<void> {
  await expect(page.getByTestId("guide-bar")).toContainText(`第 ${n} 步／共 ${m} 步：${title}`);
  await expect(page.getByTestId("guide-steps").locator("[aria-current=step]")).toContainText(title);
}

/** 剛完成的步驟：提示列出現「前往下一步」，按下後前往下一步的頁面。 */
async function goNext(page: Page, n: number, m: number, title: string): Promise<void> {
  const bar = page.getByTestId("guide-bar");
  await expect(bar).toContainText(`已完成 第 ${n} 步／共 ${m} 步：${title}`);
  await bar.getByTestId("guide-next").click();
}

test("beginner completes retail setup and sales flow then unlocks", async ({ page }) => {
  await buildWorkspace(page, "引導練習商店", "retail");

  // 引導首頁：第一步「建立工作區」已完成，目前是第 2 步；全站搜尋在引導期間隱藏
  const step = guideHome(page).getByTestId("guide-step-card");
  await expect(step).toContainText("第 2 步／共 5 步");
  await expect(step).toContainText("補充營運測試幣");
  await expect(page.getByTestId("guide-steps").getByTestId("guide-step-done")).toHaveCount(1);
  await expect(page.getByTestId("guide-others")).toBeVisible();
  await expect(page.locator(".cbar__search")).toHaveCount(0);
  await guideHome(page).getByTestId("guide-step-go").click();

  // 第 2 步：替商家錢包補充測試幣
  await expect(page).toHaveURL(/#\/m\/wallets$/);
  await expectCurrent(page, 2, 5, "補充營運測試幣");
  await card(page, "wallet", /^商家$/).getByRole("button", { name: "補充測試幣" }).click();
  await page.getByRole("dialog").getByLabel("金額（SIM）").fill("5000");
  await submit(page, "確認補充");
  await goNext(page, 2, 5, "補充營運測試幣");

  // 第 3 步：進貨
  await expect(page).toHaveURL(/#\/m\/inventory$/);
  await expectCurrent(page, 3, 5, "進貨");
  await card(page, "product", PRODUCT).getByRole("button", { name: "採購入庫" }).click();
  await page.getByRole("dialog").getByLabel("入庫數量").fill("4");
  await submit(page, "確認入庫");
  await goNext(page, 3, 5, "進貨");

  // 第 4 步：建立買家錢包；第 5 步也在錢包頁，提示列直接換成下一步
  await expect(page).toHaveURL(/#\/m\/wallets$/);
  await expectCurrent(page, 4, 5, "建立買家錢包");
  await page.getByTestId("create-wallet").click();
  await page.getByRole("dialog").getByLabel("買家錢包名稱").fill(BUYER);
  await submit(page, "確認模擬操作");
  await expectCurrent(page, 5, 5, "補充買家測試幣");

  // 第 5 步：替買家錢包補充測試幣
  await card(page, "wallet", BUYER).getByRole("button", { name: "補充測試幣" }).click();
  await page.getByRole("dialog").getByLabel("金額（SIM）").fill("2000");
  await submit(page, "確認補充");
  // 零售只有一條可用流程（完成一筆銷售），開店設定完成後直接進入流程
  await goNext(page, 5, 5, "補充買家測試幣");

  // 流程第 1 步：建立訂單
  await expect(page).toHaveURL(/#\/m\/sales$/);
  await expectCurrent(page, 1, 3, "建立訂單");
  await page.getByTestId("create-order").click();
  const orderDialog = page.getByRole("dialog");
  await orderDialog.getByLabel("買家錢包").selectOption({ label: BUYER });
  await orderDialog.getByLabel(new RegExp(PRODUCT)).fill("2");
  await submit(page, "建立訂單");
  await expectCurrent(page, 2, 3, "收款");

  // 流程第 2 步：付清訂單
  const order = page.locator("article[data-kind=order]").filter({ hasText: BUYER });
  await expect(order).toHaveCount(1);
  await order.getByRole("button", { name: "模擬付款" }).click();
  await submit(page, "確認付款");
  await expectCurrent(page, 3, 3, "出貨");

  // 流程第 3 步：全部出貨。最後一步完成後不必再按按鈕，自動解鎖。
  await order.getByRole("button", { name: "分批出貨" }).click();
  await page.getByRole("dialog").getByLabel(new RegExp(PRODUCT)).fill("2");
  await submit(page, "確認出貨");

  // 仍在銷售頁：完整選單回來，提示列改為完成訊息並連到工作總覽
  await expect(page).toHaveURL(/#\/m\/sales$/);
  await expect(page.getByTestId("guide-steps")).toHaveCount(0);
  const bar = page.getByTestId("guide-bar");
  await expect(bar).toContainText("你完成了一筆完整交易");
  await expect(page.getByText("進入完整模式")).toHaveCount(0);
  await bar.getByTestId("guide-bar-home").click();

  // 工作總覽顯示一次完成卡片：可以查看模擬報表或關閉
  await expect(page).toHaveURL(/#\/overview$/);
  const done = page.getByTestId("guide-complete");
  await expect(done).toContainText("你完成了一筆完整交易");
  await expect(done.getByTestId("guide-reports")).toBeVisible();

  // 完整模式：工作總覽與完整選單回來，引導步驟清單與「其他功能」消失
  await expect(page.getByTestId("page-overview")).toBeVisible();
  await expect(page.getByTestId("guide-steps")).toHaveCount(0);
  await expect(page.getByTestId("guide-others")).toHaveCount(0);
  await expect(page.getByTestId("guide-bar")).toHaveCount(0);
  const nav = page.getByRole("navigation", { name: "艦橋導覽" });
  for (const label of ["工作總覽", "沉浸教學", "商品庫存", "模擬報表", "設定與資料"]) {
    await expect(nav.getByRole("link", { name: label })).toBeVisible();
  }
  await expect(page.locator(".cbar__search")).toHaveCount(1);

  await done.getByTestId("guide-complete-dismiss").click();
  await expect(page.getByTestId("guide-complete")).toHaveCount(0);
});

test("expert skips guide", async ({ page }) => {
  await buildWorkspace(page, "直接上手商店", "retail");
  await skipGuide(page);
  await expect(page.getByTestId("first-run-guide")).toBeVisible();
  await expect(page.getByTestId("guide-others")).toHaveCount(0);
  await expect(page.getByRole("navigation", { name: "艦橋導覽" }).getByRole("link", { name: "沉浸教學" })).toBeVisible();

  // 設定頁可以重新開啟引導，首頁回到引導首頁
  await page.goto("/#/settings");
  await page.getByTestId("guide-restart").click();
  await expect(page).toHaveURL(/#\/overview$/);
  await expect(guideHome(page).getByTestId("guide-step-card")).toContainText("第 2 步／共 5 步");

  // 建置精靈頁（已有工作區）也能跳過引導
  await page.goto("/#/build");
  const existing = page.getByTestId("build-existing");
  await existing.getByTestId("guide-skip").click();
  await expect(existing.getByTestId("guide-skip")).toHaveCount(0);
  await page.goto("/#/overview");
  await expect(page.getByTestId("page-overview")).toBeVisible();
  await expect(page.getByTestId("guide-steps")).toHaveCount(0);
});

test("font scale persists", async ({ page }) => {
  await buildWorkspace(page, "字級測試商店", "retail");
  const factor = () =>
    page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue("--font-scale").trim());
  expect(await factor()).toBe("1");

  await page.getByRole("button", { name: "外觀" }).click();
  await page.getByRole("group", { name: "字級" }).getByRole("button", { name: "特大", exact: true }).click();
  await expect.poll(factor).toBe("1.25");

  await page.reload();
  await expect(guideHome(page)).toBeVisible();
  expect(await factor()).toBe("1.25");
  const stored = await page.evaluate(() => localStorage.getItem("erpcrm.font-scale.v1"));
  expect(JSON.parse(stored ?? "null")).toEqual({ version: 1, scale: "xl" });
});

test("guided home and guide bar on a 390px phone", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await buildWorkspace(page, "手機引導測試", "retail");
  const home = guideHome(page);
  await expect(home.getByTestId("guide-step-card")).toContainText("第 2 步／共 5 步");
  await expect(page.getByTestId("guide-steps")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("guide-home-390.png") });

  // 步驟頁：提示列可見、只有一行標題加一個按鈕，說明預設收合，不超出畫面寬度
  await home.getByTestId("guide-step-go").click();
  const bar = page.getByTestId("guide-bar");
  await expect(bar).toBeVisible();
  await expect(bar).toContainText("第 2 步／共 5 步：補充營運測試幣");
  await expect(page.getByTestId("guide-body")).toBeHidden();
  await expect(bar.getByRole("link")).toHaveCount(1);
  const box = (await bar.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await page.getByTestId("guide-toggle").click();
  await expect(page.getByTestId("guide-body")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("guide-bar-390.png") });
});
