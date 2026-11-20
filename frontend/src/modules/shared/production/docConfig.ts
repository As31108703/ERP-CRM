import type { DocOut, LineColumn } from "../../../api/types";

export interface HeaderField {
  key: string;
  label: string;
  /**
   * `item`：商品選擇（存商品 id）；`money`：輸入元、送出整數分（欄位名是 `*_minor`）；
   * `qty`：數量字串（最多 4 位小數，大於 0）。
   */
  type: "text" | "date" | "textarea" | "checkbox" | "select" | "warehouse" | "supplier" | "customer" | "number" | "item" | "money" | "qty";
  options?: { value: string; label: string }[];
  /** 下拉選項改取後端 `/erp/options` 的這一組（例如付款方式 `payment_terms`）；前端不另存名稱。 */
  optionsFrom?: "payment_terms";
  required?: boolean;
  /** 建立後不能改（不放進修改的內容）。 */
  createOnly?: boolean;
  /** 只有一個倉庫時預設不顯示；`always` 表示一定顯示（例如調撥的兩個倉庫）。 */
  always?: boolean;
  hint?: string;
  /** 使用者沒有改過就不送（讓後端依客戶或供應商資料帶預設值）。 */
  sendIfChanged?: boolean;
  default?: string | boolean;
  /** 下拉沒有選擇時顯示的文字（預設：必填「（請選擇）」，倉庫非必填「（不指定）」）。 */
  emptyLabel?: string;
  /** 依表單目前的值決定是否顯示（例如勾選委外才出現供應商）；不顯示的欄位不檢查必填、也不送出。 */
  visibleIf?: (ctx: FieldContext) => boolean;
  /** 後端回這些錯誤代碼時，這個欄位標紅（例如超領時的原因欄）。 */
  errorCodes?: string[];
  /** `item` 欄位：已存單據的商品顯示文字（例如「F001 支架」）。 */
  savedText?: (doc: DocOut) => string;
  /**
   * `item` 欄位：使用者選了商品（或清掉）後呼叫，讓頁面依商品資料預填其他欄位。`set` 填進表單並
   * 當作使用者改過（`sendIfChanged` 的欄位也會送出）。
   */
  onPick?: (id: string | null, set: (key: string, value: unknown) => void) => void | Promise<void>;
}

export interface FieldContext {
  form: Record<string, unknown>;
  doc: DocOut | null;
  hasLotItems: boolean;
}

export interface ConvertSpec {
  key: string;
  label: string;
  /** 新單據的 API 基底（POST 目標）與頁面網址基底。 */
  base: string;
  path: string;
  body: (doc: DocOut) => Record<string, unknown>;
}

/** 一種單據頁的設定：路徑、表頭欄位、明細欄位與轉單按鈕。特別的畫面以 slot 補。 */
export interface DocConfig {
  base: string;
  kind: string;
  title: string;
  /** 單據頁的標題依單據內容（例如委外工單的領料單叫「發料到協力廠」）；沒有設定時用 `title`。 */
  titleOf?: (doc: DocOut) => string;
  /** 清單頁與單據頁的網址基底，例如 `/erp/purchasing/orders`。 */
  path: string;
  writePermission: string;
  headerFields: HeaderField[];
  columns: LineColumn[];
  /** 明細單價在 API 的欄位名（分）；沒有單價的單據不填。 */
  priceField?: string;
  /** 儲存時原樣帶回的明細欄位（例如來源明細、單位）。 */
  keepKeys?: string[];
  /** `editor`：LineEditor；`custom`：頁面自己以 slot 處理；`none`：沒有明細編輯。 */
  lines?: "editor" | "custom" | "none";
  allowFraction?: boolean;
  /** 明細可以指定倉庫（多倉時顯示）；`false` 表示後端不看明細倉庫，例如調撥用表頭的兩個倉庫。 */
  lineWarehouse?: boolean;
  /** 明細顯示套用的價格規則（`applied_rule_label`）並可勾選「不套用」（`remove_rule: true`）。 */
  priceRules?: boolean;
  /** 數量可以填 0（銷貨退回的純折讓列，須搭配折讓金額）。 */
  allowZeroQty?: boolean;
  /** 可編輯的狀態，預設只有 `draft`。 */
  draftStatuses?: string[];
  /** 動作（verb）成功後，結果是另一張單據時要前往的頁面基底，例如 `{ to_order: "/erp/sales/orders" }`。 */
  verbNavigate?: Record<string, string>;
  converts?: (doc: DocOut) => ConvertSpec[];
  /** 單據不能作廢時，後端的替代做法 `kind` → 轉單。 */
  alternatives?: Record<string, ConvertSpec>;
  /** 逐列檢查（回傳錯誤訊息或 null），例如退回數量上限。 */
  checkLine?: (line: Record<string, unknown>, index: number, source: Record<string, unknown>) => string | null;
  /** 明細欄位沒填時的預設值（例如調整單的 `direction`）。 */
  lineDefaults?: Record<string, unknown>;
  /** 只能由其他單據轉出（退回單），清單頁不提供「新增」。 */
  noCreate?: boolean;
  /** 清單頁的「匯出 CSV」（SP6 Task 20 的清單匯出，例如訂單）；沒有設定時不顯示。 */
  listExport?: { url: string; filename: string };
  /** 新單據的建立內容（預設：表頭欄位加明細）。 */
  buildCreate?: (header: Record<string, unknown>, lines: Record<string, unknown>[]) => Record<string, unknown>;
  /** 後端 `create_actions` 的單據種類 → 建立方式（POST 目標與頁面）；按鈕文字取自後端。沒登記的種類顯示為停用按鈕。 */
  createActions?: Record<string, ConvertSpec>;
  /** 每次讀進單據（或開新單據，`doc` 為 null）後呼叫，讓頁面以 slot 自己管理的內容（例如用料表）重設。 */
  onLoad?: (doc: DocOut | null) => void;
  /**
   * 儲存時一併送出的內容（頁面自己管理的部分）；回傳字串表示檢查不通過（顯示為錯誤訊息）。
   * 有這個設定時，`custom` 明細的單據也顯示「儲存」。
   */
  extraBody?: (creating: boolean, form: Record<string, unknown>) => Record<string, unknown> | string | Promise<Record<string, unknown> | string>;
  /** 頁面自己管理的內容是否有未儲存的修改（動作前先儲存）。 */
  extraDirty?: (form: Record<string, unknown>) => boolean;
  /**
   * 寫入失敗時以後端的錯誤代碼調整表單（例如後端說委外工單要選供應商時，勾起「委外加工」讓欄位出現）。
   * `set` 填進表單並當作使用者改過。
   */
  onError?: (code: string, set: (key: string, value: unknown) => void) => void;
  /** 需要另填內容的動作（頁面以 slot 自己畫表單），不放進一般的次要按鈕。 */
  pageVerbs?: string[];
}

/** 後端給了這個畫面還不會建立的單據種類時，停用按鈕上的說明。 */
export const UNSUPPORTED_HINT = "這個畫面還不能建立這種單據，請更新到最新版本後再試。";
