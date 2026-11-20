import { onMounted, ref } from "vue";
import { get } from "../../../api/client";

/** `stocked` 只有商品種類才有：後端定義該種類有沒有庫存（勞務、組合商品沒有）。 */
export interface ErpOption { value: string; label: string; stocked?: boolean }
/** 載具類別：`pattern` 是號碼格式（正規表示式，沒有時不檢查）、`verify` 是要問加值中心的種類（例如 `mobile_barcode`）。 */
export interface CarrierTypeOption extends ErpOption { pattern?: string | null; verify?: string | null }
export interface ErpOptions { item_types: ErpOption[]; ledger_item_types: ErpOption[]; channel_kinds: ErpOption[]; tax_types: ErpOption[]; replenish_kinds: ErpOption[]; einvoice_carrier_types: CarrierTypeOption[]; einvoice_external_kinds: ErpOption[]; einvoice_default_carrier_policies: ErpOption[]; einvoice_zero_tax_reasons: ErpOption[]; einvoice_customs_marks: ErpOption[]; warehouse_kinds: ErpOption[]; payment_terms: ErpOption[] }

/**
 * 選項與名稱來自後端自己的定義（`GET /api/v1/erp/options`）：商品種類（沒有啟用製造模組時不含
 * 半成品、成品）、存貨明細帳可篩選的商品種類（只有有庫存的種類）、通路種類、稅別、補貨方式與電子發票的載具類別、外部發票種類、預設載具方式、零稅率原因與通關方式（SP4 Task 13）、倉庫種類與客戶／供應商的付款方式（SP6）。前端不另存一份名稱表；讀不到時下拉為空，已存資料改用輸出的 `*_label`。
 * 預設在掛上時讀一次；`immediate: false` 時不自動讀，由呼叫端在真的要用時呼叫 `reload`（例如對話框打開時）。
 * 同一頁的子元件不要各自再讀一次，由頁面把選項以 prop 傳下去。
 */
export function useErpOptions(config: { immediate?: boolean } = {}) {
  const options = ref<ErpOptions>({ item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [], replenish_kinds: [], einvoice_carrier_types: [], einvoice_external_kinds: [], einvoice_default_carrier_policies: [], einvoice_zero_tax_reasons: [], einvoice_customs_marks: [], warehouse_kinds: [], payment_terms: [] });
  const loaded = ref(false);
  /** 讀取失敗（清單是空的不代表後端沒有選項）。 */
  const failed = ref(false);
  async function load(): Promise<void> {
    try {
      const res = await get<Partial<ErpOptions>>("/api/v1/erp/options");
      options.value = { item_types: res.item_types ?? [], ledger_item_types: res.ledger_item_types ?? [], channel_kinds: res.channel_kinds ?? [], tax_types: res.tax_types ?? [], replenish_kinds: res.replenish_kinds ?? [], einvoice_carrier_types: res.einvoice_carrier_types ?? [], einvoice_external_kinds: res.einvoice_external_kinds ?? [], einvoice_default_carrier_policies: res.einvoice_default_carrier_policies ?? [], einvoice_zero_tax_reasons: res.einvoice_zero_tax_reasons ?? [], einvoice_customs_marks: res.einvoice_customs_marks ?? [], warehouse_kinds: res.warehouse_kinds ?? [], payment_terms: res.payment_terms ?? [] };
      failed.value = false;
    } catch {
      failed.value = true;
      options.value = { item_types: [], ledger_item_types: [], channel_kinds: [], tax_types: [], replenish_kinds: [], einvoice_carrier_types: [], einvoice_external_kinds: [], einvoice_default_carrier_policies: [], einvoice_zero_tax_reasons: [], einvoice_customs_marks: [], warehouse_kinds: [], payment_terms: [] };
    } finally {
      loaded.value = true;
    }
  }
  if (config.immediate !== false) onMounted(() => void load());
  return { options, loaded, failed, reload: load };
}
