import { expect, type Page } from "@playwright/test";

/**
 * 端對端測試共用的工作區操作。新工作區一律以新手引導模式開始，
 * 首頁是引導首頁（`guide-home`）；需要完整模式的測試在建置後呼叫 `skipGuide`。
 */

/** 用建置精靈建立工作區，停在引導首頁。 */
export async function buildWorkspace(page: Page, company: string, industry = "general"): Promise<void> {
  await page.goto("/#/build");
  await expect(page.getByTestId("page-build")).toBeVisible();
  await page.getByTestId("company-input").fill(company);
  await page.locator(`[data-industry="${industry}"]`).click();
  await page.getByTestId("build-next").click();
  await expect(page.getByTestId("step-heading")).toHaveText("確認推薦功能");
  await page.getByTestId("build-next").click();
  await expect(page.getByTestId("step-heading")).toHaveText("建立我的系統");
  await expect(page.getByTestId("build-summary")).toContainText(company);
  await page.getByTestId("build-create").click();
  await expect(page).toHaveURL(/#\/overview$/);
  await expect(page.locator("div[data-testid=guide-home]")).toBeVisible();
}

/** 在引導首頁按「跳過引導」，回到完整的工作總覽。 */
export async function skipGuide(page: Page): Promise<void> {
  await page.goto("/#/overview");
  await page.locator("div[data-testid=guide-home]").getByTestId("guide-skip").click();
  await expect(page.getByTestId("page-overview")).toBeVisible();
  await expect(page.getByTestId("guide-steps")).toHaveCount(0);
}

/** 建立工作區後直接跳過引導：沿用完整模式的既有測試使用。 */
export async function buildFullWorkspace(page: Page, company: string, industry = "general"): Promise<void> {
  await buildWorkspace(page, company, industry);
  await skipGuide(page);
}
