import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { get, getCompanyId, getMode } from "../api/client";
import type { LimitsView } from "../api/types";

export const LIMITS_API = "/api/v1/limits";

/** 唯讀時後端沒有給說明（不應發生）的備用句。 */
export const READ_ONLY_FALLBACK = "目前只能查詢與匯出";

/**
 * 公司目前的限制（`GET /api/v1/limits`，preflight R-42）：唯讀色帶、用量提醒與寫入按鈕的停用
 * （`lib/writeGuard`）都看這裡。訊息一律照登後端的 `message`。
 * 正式模式每次讀取公司資料（`companyView` 換新）後由外殼重新讀取；寫入回 403 `read_only` 時也重讀。
 * 讀不到（舊後端 404、網路錯誤）時保留上一份，不影響畫面其他部分。
 */
export const useLimitsStore = defineStore("limits", () => {
  const data = ref<LimitsView | null>(null);
  /** 這份資料屬於哪一家公司（換公司時不沿用上一家的狀態）。 */
  const companyId = ref<string | null>(null);
  let generation = 0;

  const readOnly = computed(() => data.value?.write_allowed === false);
  /** 唯讀時的說明（後端的句子）；可以寫入時為 null。 */
  const readOnlyMessage = computed(() => (readOnly.value ? data.value?.message || READ_ONLY_FALLBACK : null));

  async function load(): Promise<void> {
    const company = getCompanyId();
    if (getMode() !== "production" || !company) {
      reset();
      return;
    }
    const gen = ++generation;
    if (companyId.value !== company) data.value = null;
    try {
      const view = await get<LimitsView>(LIMITS_API);
      if (gen !== generation || getCompanyId() !== company) return;
      data.value = view && typeof view === "object" && typeof view.write_allowed === "boolean" ? view : null;
      companyId.value = company;
    } catch {
      // 讀不到時保留上一份（同一家公司）
    }
  }

  function reset(): void {
    generation++;
    data.value = null;
    companyId.value = null;
  }

  return { data, readOnly, readOnlyMessage, load, reset };
});
