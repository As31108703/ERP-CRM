import { beforeEach } from "vitest";
import { resetBusy } from "./quiet";

// 每個測試一個世代：上一個測試留下的請求與換頁不影響這個測試的「忙不忙」
beforeEach(() => resetBusy());
