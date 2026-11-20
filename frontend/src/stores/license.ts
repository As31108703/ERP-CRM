import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { get, getCompanyId, getMode } from "../api/client";
import type { LicenseView } from "../api/types";

export const LICENSE_API = "/api/v1/license";

/** 授權的提示色帶負責的狀態：到期前（`warning`）與過期寬限期（`grace`）。 */
const BAND_STATES = new Set(["warning", "grace"]);

/**
 * 自架版的授權狀態（`GET /api/v1/license`）：頁尾的「授權給：…」與頂端的授權提示都看這裡。
 * 外殼在自架版每次讀到公司資料後重讀（與 `/api/v1/limits` 同時）；雲端版與模擬模式不讀。
 * 讀不到時保留上一份（同一家公司），不影響畫面其他部分。
 */
export const useLicenseStore = defineStore("license", () => {
  const data = ref<LicenseView | null>(null);
  const companyId = ref<string | null>(null);
  /** 這家公司的授權狀態已經讀過一次（成功或失敗）；讀到之前唯讀色帶不先顯示授權提示。 */
  const settled = ref(false);
  let generation = 0;

  /** 頂端提示：過期寬限期每個人都看到（紅色）；到期前只有老闆與會計看到（後端的 `remind`）。 */
  const band = computed<{ tone: "danger" | "warn"; message: string } | null>(() => {
    const d = data.value;
    if (!d || !d.message || !BAND_STATES.has(d.state)) return null;
    if (d.state === "grace") return { tone: "danger", message: d.message };
    return d.remind ? { tone: "warn", message: d.message } : null;
  });
  /** 授權提示由授權色帶負責（唯讀色帶不重複顯示同一句）。 */
  const ownsNotice = computed(() => Boolean(data.value && BAND_STATES.has(data.value.state)));

  async function load(): Promise<void> {
    const company = getCompanyId();
    if (getMode() !== "production" || !company) {
      reset();
      return;
    }
    const gen = ++generation;
    if (companyId.value !== company) {
      data.value = null;
      settled.value = false;
    }
    try {
      const view = await get<LicenseView>(LICENSE_API);
      if (gen !== generation || getCompanyId() !== company) return;
      data.value = view && typeof view === "object" && typeof view.state === "string" ? view : null;
      companyId.value = company;
      settled.value = true;
    } catch {
      // 讀不到時保留上一份（同一家公司）；唯讀色帶改回照登 /limits 的提示
      if (gen === generation && getCompanyId() === company) {
        companyId.value = company;
        settled.value = true;
      }
    }
  }

  function reset(): void {
    generation++;
    data.value = null;
    companyId.value = null;
    settled.value = false;
  }

  return { data, settled, band, ownsNotice, load, reset };
});
