import { beforeEach } from "vitest";
import { resetBusy } from "./quiet";

// 每個測試一個世代：上一個測試留下的請求與換頁不影響這個測試的「忙不忙」
beforeEach(() => resetBusy());

// jsdom 沒有下載：點帶 `download` 的連結（下載檔案用的暫時 <a>）時不做事，免得每次都印出
// 「Not implemented: navigation」。要檢查下載內容的測試照樣可以 spyOn 這個方法。
const click = HTMLAnchorElement.prototype.click;
HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
  if (this.hasAttribute("download")) return;
  click.call(this);
};
