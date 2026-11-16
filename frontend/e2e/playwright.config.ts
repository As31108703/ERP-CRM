import { fileURLToPath } from "node:url";
import { defineConfig, devices } from "@playwright/test";

const here = fileURLToPath(new URL(".", import.meta.url));

/**
 * 端對端煙霧測試：對 `docker compose up -d --build` 起來的完整系統執行。
 * 預設網址為 http://localhost:8080；8080 被占用而改用其他連接埠時，以 E2E_BASE_URL 指定。
 * 每個測試使用全新的瀏覽器 context，因此各自取得新的 session 與工作區。
 *
 * 兩個專案：
 * - `chromium`：模擬模式（E2E_BASE_URL），`production*.spec.ts` 以外的全部測試；
 * - `production`：正式模式（E2E_PROD_BASE_URL，預設 http://localhost:18081），`production*.spec.ts`
 *   （地基的 `production.spec.ts`、進銷存情境一 `production-retail.spec.ts`、製造情境二
 *   `production-manufacturing.spec.ts`、會計情境 `production-accounting.spec.ts` 與年結
 *   `production-accounting-year.spec.ts`），
 *   需要 `docker-compose.production.yaml` 起來的 frontend-prod、backend-prod、worker-prod 與 Mailpit
 *   （Mailpit API 預設 http://localhost:8025，以 E2E_MAILPIT_URL 指定）。
 *   只跑一邊時加 `--project chromium` 或 `--project production`。
 */
export default defineConfig({
  testDir: here,
  testMatch: "**/*.spec.ts",
  outputDir: fileURLToPath(new URL("../test-results", import.meta.url)),
  timeout: 90_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: process.env.E2E_BASE_URL ?? "http://localhost:8080",
    locale: "zh-TW",
    timezoneId: "Asia/Taipei",
    acceptDownloads: true,
    trace: "retain-on-failure",
  },
  projects: [
    { name: "chromium", testIgnore: "**/production*.spec.ts", use: { ...devices["Desktop Chrome"] } },
    {
      name: "production",
      testMatch: "**/production*.spec.ts",
      use: { ...devices["Desktop Chrome"], baseURL: process.env.E2E_PROD_BASE_URL ?? "http://localhost:18081" },
    },
  ],
});
