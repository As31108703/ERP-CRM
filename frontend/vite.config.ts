/// <reference types="vitest/config" />
import { fileURLToPath } from "node:url";
import { defineConfig, type Plugin } from "vite";
import vue from "@vitejs/plugin-vue";

/**
 * 平台管理後台（`/platform/…`，子專案 6 Task 14）是另一個入口 `platform.html`。正式環境由 nginx
 * 的 `location /platform/` 送出 platform.html；開發伺服器與 `vite preview` 在這裡做同樣的事（沒有
 * 副檔名的 `/platform` 路徑一律改送 platform.html，讓前端路由接手）。
 */
function platformEntry(): Plugin {
  const rewrite = (req: { url?: string }, _res: unknown, next: () => void): void => {
    const path = (req.url ?? "").split(/[?#]/)[0];
    if ((path === "/platform" || path.startsWith("/platform/")) && !/\.[a-z0-9]+$/i.test(path)) req.url = "/platform.html";
    next();
  };
  return {
    name: "erpcrm-platform-entry",
    configureServer(server) {
      server.middlewares.use(rewrite);
    },
    // `vite preview`（端對端測試的專用環境）也照 nginx 的規則送出 platform.html
    configurePreviewServer(server) {
      server.middlewares.use(rewrite);
    },
  };
}

export default defineConfig({
  plugins: [vue(), platformEntry()],
  build: {
    rollupOptions: {
      // 兩個入口：一般使用者的 index.html 與平台管理後台的 platform.html（各自的 bundle）
      input: {
        main: fileURLToPath(new URL("./index.html", import.meta.url)),
        platform: fileURLToPath(new URL("./platform.html", import.meta.url)),
      },
    },
  },
  server: {
    proxy: {
      "/api": { target: "http://localhost:8000", changeOrigin: false },
    },
  },
  test: {
    environment: "jsdom",
    include: ["tests/**/*.spec.ts"],
    setupFiles: ["tests/setup.ts"],
    // 頁面測試會走完整的路由、延遲載入與多次請求；機器負載高（例如同時跑另一組測試）時 5 秒不夠
    testTimeout: 20000,
  },
});
