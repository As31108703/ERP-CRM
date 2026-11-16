import { flushPromises } from "@vue/test-utils";

/**
 * 測試裡「等畫面跟上」的共用做法：不是固定等幾輪（機器負載高時一輪可能來不及），而是等到
 * 畫面連續幾輪沒變、沒有進行中的請求與換頁，而且安靜了一小段時間（延遲載入的元件不經過請求）。
 * 不推進計時器：防抖照真實時間，要等防抖後的請求請用條件等待（`waitFor`）。
 */
export const busy = {
  /** `stubApi` 收到、前端還沒讀完回應的請求數。 */
  inflight: 0,
  /** 還沒完成的換頁（路由守衛與延遲載入的頁面元件）。 */
  navigating: 0,
};

/** 等待上限（毫秒）：機器很忙時也夠讓畫面跟上，又不會讓真正卡住的測試拖太久。 */
const LIMIT_MS = 4000;
/** 什麼事都沒發生多久才算安靜（毫秒）。 */
const QUIET_MS = 15;

export async function quiet(): Promise<void> {
  const deadline = Date.now() + LIMIT_MS;
  let last = "";
  let still = 0;
  let quietSince = Date.now();
  for (let round = 0; Date.now() < deadline; round++) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 0));
    const html = document.body.innerHTML;
    if (html !== last || busy.inflight > 0 || busy.navigating > 0) quietSince = Date.now();
    still = html === last ? still + 1 : 0;
    last = html;
    // 故意不回應的請求或換頁（測「讀取中」的畫面）在畫面多輪不變後也結束，不會一直等到上限
    if (round >= 3 && ((still >= 3 && Date.now() - quietSince >= QUIET_MS) || still >= 40)) return;
  }
}
