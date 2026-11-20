import { createApp } from "vue";
import { createPinia } from "pinia";
import App from "./App.vue";
import { captureLinkToken } from "./lib/linkToken";
import { captureSupportToken } from "./lib/supportMode";
import { createAppRouter } from "./router";
import { usePreferencesStore } from "./stores/preferences";
import "./themes/fonts";
import "./themes/tokens.css";
import "./themes/base.css";

// 平台支援人員的入口（/?support_token=…）：任何請求之前先取出權杖並以 replaceState 從網址移除，
// 改到 /#/support 由使用者確認後才兌換（preflight R-27、R-29）
captureSupportToken();

const app = createApp(App);
const pinia = createPinia();
app.use(pinia);
// 先建立偏好 store，讓 <html data-theme-id/data-theme/data-density> 在第一次繪製前就套好。
usePreferencesStore(pinia);
// 信件連結（/verify#token=…）：建立 hash 路由前先取出權杖並清掉網址中的權杖
captureLinkToken();
app.use(createAppRouter());
app.mount("#app");
