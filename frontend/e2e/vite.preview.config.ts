import { defineConfig, mergeConfig } from "vite";
import base from "../vite.config";

/**
 * 端對端測試專用環境的前端（`scripts/e2e_launch.sh` 啟動）：`vite preview` 送出建置好的 `dist`，
 * 把 `/api` 轉到主機上的 e2e 後端（`E2E_PREVIEW_BACKEND`，例如 http://127.0.0.1:18383）。
 * 不改 Host 標頭（`changeOrigin: false`），後端的 Origin 比對與平台管理後台的網域限制才和正式環境
 * 經由 nginx 時相同；`/platform/…` 由 vite.config.ts 的外掛改送 platform.html。
 */
const backend = process.env.E2E_PREVIEW_BACKEND;
if (!backend) throw new Error("請設定 E2E_PREVIEW_BACKEND（e2e 後端的網址）");

export default mergeConfig(
  base,
  defineConfig({
    preview: {
      host: "127.0.0.1",
      strictPort: true,
      proxy: { "/api": { target: backend, changeOrigin: false } },
    },
  }),
);
