import { describe, expect, it } from "vitest";
import { launchTargetProblem, selfHostedTargetProblem, type Env } from "../e2e/launchGuard";

// 子專案 6 端對端情境的目標檢查：不能打到你平常使用的環境（不需要啟動任何服務）
const OK: Env = {
  E2E_PROD_BASE_URL: "http://localhost:18382",
  E2E_PLATFORM_BASE_URL: "http://127.0.0.1:18382",
  E2E_MAILPIT_URL: "http://127.0.0.1:18325",
  E2E_PROD_CLI: "/x/scripts/e2e_launch.sh cli prod",
  E2E_PROD_TOOL: "/x/scripts/e2e_launch.sh tool",
};

describe("launchTargetProblem", () => {
  it("accepts the dedicated e2e environment", () => {
    expect(launchTargetProblem(OK)).toBeNull();
  });

  it("requires every variable", () => {
    for (const key of Object.keys(OK)) {
      expect(launchTargetProblem({ ...OK, [key]: "" }), key).toMatch(/專用的 e2e 環境/);
    }
  });

  it.each(["18080", "18081", "18082"])("rejects the app port %s for the prod and platform URLs", (port) => {
    expect(launchTargetProblem({ ...OK, E2E_PROD_BASE_URL: `http://localhost:${port}` })).toContain(`E2E_PROD_BASE_URL 不能指向 ${port}`);
    expect(launchTargetProblem({ ...OK, E2E_PLATFORM_BASE_URL: `http://127.0.0.1:${port}` })).toContain(`E2E_PLATFORM_BASE_URL 不能指向 ${port}`);
  });

  it("rejects the usual Mailpit", () => {
    expect(launchTargetProblem({ ...OK, E2E_MAILPIT_URL: "http://localhost:8025" })).toContain("E2E_MAILPIT_URL 不能指向 8025");
  });

  it("requires prod and platform to be the same frontend", () => {
    expect(launchTargetProblem({ ...OK, E2E_PLATFORM_BASE_URL: "http://127.0.0.1:18384" })).toContain("同一個埠");
    // 沒寫埠時以通訊協定的預設埠比較
    expect(launchTargetProblem({ ...OK, E2E_PROD_BASE_URL: "https://erp.example.test", E2E_PLATFORM_BASE_URL: "https://platform.example.test" })).toBeNull();
  });

  it("rejects malformed URLs", () => {
    expect(launchTargetProblem({ ...OK, E2E_PROD_BASE_URL: "localhost:18382x" })).toBeTruthy();
    expect(launchTargetProblem({ ...OK, E2E_MAILPIT_URL: "not a url" })).toContain("不是有效的網址");
  });
});

describe("selfHostedTargetProblem", () => {
  const SELF: Env = {
    E2E_SELF_BASE_URL: "http://localhost:18384",
    E2E_SELF_OWNER_EMAIL: "owner@e2e.example.com",
    E2E_SELF_OWNER_PASSWORD: "x",
    E2E_SELF_LICENSE_FILE: "/tmp/license.txt",
  };

  it("accepts the dedicated self-hosted backend", () => {
    expect(selfHostedTargetProblem(SELF)).toBeNull();
  });

  it.each(["18080", "18081", "18082"])("rejects the app port %s", (port) => {
    expect(selfHostedTargetProblem({ ...SELF, E2E_SELF_BASE_URL: `http://localhost:${port}` })).toContain(`不能指向 ${port}`);
  });

  it("requires every variable", () => {
    for (const key of Object.keys(SELF)) expect(selfHostedTargetProblem({ ...SELF, [key]: "" }), key).toMatch(/e2e\.env/);
  });
});
