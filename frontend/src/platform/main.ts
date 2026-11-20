import { createApp } from "vue";
import "../themes/fonts";
import "../themes/tokens.css";
import "../themes/base.css";
import "./platform.css";
import PlatformApp from "./PlatformApp.vue";
import { captureInviteToken } from "./platformApi";
import { createPlatformRouter } from "./router";

/**
 * 平台管理後台的入口（platform.html，子專案 6 Task 14）。與一般使用者的前端（main.ts）是兩個 bundle：
 * 不共用 store、工作階段或路由，只共用 `src/ui` 元件、主題與純函式。
 */

// 邀請連結（/platform/accept-invite#token=…）：建立路由之前先取出權杖、只存在記憶體，並從網址移除
captureInviteToken();

const app = createApp(PlatformApp);
app.use(createPlatformRouter());
app.mount("#platform-app");
