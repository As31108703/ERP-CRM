import { onMounted, ref } from "vue";
import { get } from "../../../api/client";

/** `stocked` 只有商品種類才有：後端定義該種類有沒有庫存（勞務、組合商品沒有）。 */
export interface ErpOption { value: string; label: string; stocked?: boolean }
export interface ErpOptions { item_types: ErpOption[]; ledger_item_types: ErpOption[]; channel_kinds: ErpOption[]; tax_types: ErpOption[]; replenish_kinds: ErpOption[]; einvoice_carrier_types: ErpOption[] }

/**
 * 選項與名稱來自後端自己的定義（`GET /api/v1/erp/options`）：商品種類（沒有啟用製造模組時不含
 * 半成品、成品）、存貨明細帳可篩選的商品種類（只有有庫存的種類）、通路種類、稅別、補貨方式與電子發票的載具類別（`einvoice_carrier_types`，SP4 Task 13）。前端不另存一份名稱表；讀不到時下拉為空，已存資料改用輸出的 `*_label`。
 */
export function useErpOptions() {
  const options = ref<ErpOptions>({ item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [], replenish_kinds: [], einvoice_carrier_types: [] });
  const loaded = ref(false);
  /** 讀取失敗（清單是空的不代表後端沒有選項）。 */
  const failed = ref(false);
  async function load(): Promise<void> {
    try {
      const res = await get<Partial<ErpOptions>>("/api/v1/erp/options");
      options.value = { item_types: res.item_types ?? [], ledger_item_types: res.ledger_item_types ?? [], channel_kinds: res.channel_kinds ?? [], tax_types: res.tax_types ?? [], replenish_kinds: res.replenish_kinds ?? [], einvoice_carrier_types: res.einvoice_carrier_types ?? [] };
      failed.value = false;
    } catch {
      failed.value = true;
      options.value = { item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [], replenish_kinds: [], einvoice_carrier_types: [] };
    } finally {
      loaded.value = true;
    }
  }
  onMounted(() => void load());
  return { options, loaded, failed, reload: load };
}
