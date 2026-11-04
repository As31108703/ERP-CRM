/**
 * 匯入預檢的問題說明。代碼來自後端固定的列舉：
 * - 框架（platform/fileimport）：required_missing、number_invalid、date_invalid、enum_unmapped；
 * - 盤點檔（inventory_count）：item_not_found、item_not_in_count、lot_ambiguous、qty_invalid、qty_fraction；
 * - 門市銷售（store_sale）：item_not_found、qty_invalid、date_invalid、amount_invalid、enum_unmapped、
 *   period_closed、before_opening、duplicate_invoice、duplicate_txn、duplicate_file、negative_stock。
 * 每一句都是「哪一列、哪一欄、看到什麼、為什麼不行、怎麼改」。不認得的代碼只顯示一句通用的話，
 * 絕不把代碼本身秀給使用者。
 */
export type ProblemParams = Record<string, unknown>;

function text(v: unknown): string {
  return v === null || v === undefined ? "" : String(v).trim();
}

function pick(params: ProblemParams, ...keys: string[]): string {
  for (const k of keys) {
    const v = text(params[k]);
    if (v) return v;
  }
  return "";
}

export function problemText(code: string, params: ProblemParams, row: number, column: string | null): string {
  const at = `第 ${row} 列`;
  const col = column ?? "";
  const field = pick(params, "field_label") || column || "這個欄位";
  const value = pick(params, "value", "key");
  const seen = value ? `看到的是「${value}」` : "這一列是空的";
  switch (code) {
    case "required_missing":
      return `${at}的「${field}」沒有填。這個欄位一定要有，請在檔案補上後重新上傳，或略過這一列。`;
    case "number_invalid":
      return `${at}的「${field}」應該是數字，${seen}。請改成數字（可以有千分位逗號）後重新上傳，或略過這一列。`;
    case "date_invalid":
      return `${at}的「${field}」看不出是哪一天，${seen}。請改成像 2026/11/04 或 115/11/04 的日期後重新上傳，或略過這一列。`;
    case "enum_unmapped":
      return `${at}的「${field}」${value ? `「${value}」` : ""}還沒有設定要對應到哪個選項。請在上方「付款方式」之類的對應表選好，再重新檢查。`;
    case "item_not_found":
      return `${at}的${col || "商品編號或條碼"} ${value} 找不到商品，所以不知道要記到哪一項。請先建立這項商品，或略過這一列。`;
    case "item_not_in_count":
      return `${at}的${col || "商品"} ${value} 不在這張盤點單上（倉庫或分類不同），不能盤這一項。請略過這一列，或另外開盤點單。`;
    case "lot_ambiguous":
      return `${at}的${col || "商品"} ${value} 在盤點單上有好幾個批號，檔案分不出是哪一批。請略過這一列，改到盤點單上逐批輸入。`;
    case "qty_invalid":
      return `${at}的「${field === "這個欄位" ? "數量" : field}」不正確，${seen}。數量要是數字，請修正後重新上傳，或略過這一列。`;
    case "qty_fraction":
      return `${at}的數量${value ? `「${value}」` : ""}有小數，但這項商品只能算整數。請改成整數後重新上傳，或略過這一列。`;
    case "amount_invalid":
      return `${at}的「${field === "這個欄位" ? "含稅金額" : field}」不正確，${seen}。金額要是數字，請修正後重新上傳，或略過這一列。`;
    case "period_closed": {
      const m = pick(params, "month", "yyyymm");
      return `${at}的日期落在已結算成本的月份${m ? `（${m}）` : ""}，不能再新增資料。要補這個月的銷售，請先請會計重新開啟該月成本，或略過這一列。`;
    }
    case "before_opening":
      return `${at}的日期早於這家公司的開帳日，開帳前的銷售不能匯入。請確認日期，或略過這一列。`;
    case "duplicate_invoice": {
      const no = pick(params, "invoice_no", "key", "value");
      return `${at}的發票${no ? ` ${no}` : ""}已經匯入過了，再匯入會重複計算。請略過這一列；若要重新匯入，請先作廢原來的門市銷售單。`;
    }
    case "duplicate_txn": {
      const no = pick(params, "txn_no", "key", "value");
      return `${at}的交易序號${no ? ` ${no}` : ""}在同一家門市、同一天已經匯入過了。請略過這一列；若要重新匯入，請先作廢原來的門市銷售單。`;
    }
    case "duplicate_file":
      return `${at}所在的這份檔案已經匯入過了（檔案沒有發票號碼或交易序號，只能比對整份檔案）。重複匯入會多算一次銷售，請略過這些列。`;
    case "negative_stock": {
      const item = pick(params, "item", "item_name");
      const wh = pick(params, "warehouse", "warehouse_name");
      const after = pick(params, "after");
      return `${at}${item ? `的「${item}」` : ""}匯入後${wh ? `「${wh}」` : "該倉"}${after ? `的庫存會變成 ${after}` : "的庫存會變成負數"}。門市銷售允許先賣後補，可以照常匯入，但請記得補進貨或盤點。`;
    }
    default:
      return `${at}有一個問題，系統看不出該怎麼處理。請對照原始檔案檢查這一列，修正後重新上傳，或略過這一列。`;
  }
}

/** 全部有範本的代碼（測試與審查用，確保後端新增代碼時能一眼看出少了哪個）。 */
export const KNOWN_PROBLEM_CODES = [
  "required_missing",
  "number_invalid",
  "date_invalid",
  "enum_unmapped",
  "item_not_found",
  "item_not_in_count",
  "lot_ambiguous",
  "qty_invalid",
  "qty_fraction",
  "amount_invalid",
  "period_closed",
  "before_opening",
  "duplicate_invoice",
  "duplicate_txn",
  "duplicate_file",
  "negative_stock",
] as const;

/** 匯入種類在畫面上的欄位定義（與後端 FieldDef 相同；批次輸出若帶 `fields` 以後端為準）。 */
export interface ImportField {
  key: string;
  label: string;
  required: boolean;
  type: "text" | "number" | "date" | "enum";
  /** 列舉值 → 白話。 */
  options?: Record<string, string>;
}

export const IMPORT_KINDS: Record<string, { label: string; fields: ImportField[] }> = {
  store_sale: {
    label: "門市銷售",
    fields: [
      { key: "date", label: "日期", required: true, type: "date" },
      { key: "item_key", label: "商品（條碼或編號）", required: true, type: "text" },
      { key: "qty", label: "數量", required: true, type: "number" },
      { key: "amount", label: "含稅金額", required: true, type: "number" },
      { key: "invoice_no", label: "發票號碼", required: false, type: "text" },
      { key: "invoice_date", label: "發票日期", required: false, type: "date" },
      { key: "txn_no", label: "交易序號", required: false, type: "text" },
      { key: "member", label: "會員（編號或手機）", required: false, type: "text" },
      { key: "payment", label: "付款方式", required: false, type: "enum", options: { cash: "現金", card: "信用卡", other: "其他" } },
      { key: "unit_price", label: "單價", required: false, type: "number" },
      { key: "discount", label: "折扣", required: false, type: "number" },
      { key: "buyer_tax_id", label: "買方統一編號", required: false, type: "text" },
      { key: "invoice_status", label: "發票狀態", required: false, type: "enum", options: { valid: "有效", voided: "已作廢" } },
    ],
  },
  inventory_count: {
    label: "盤點檔",
    fields: [
      { key: "item_key", label: "商品編號或條碼", required: true, type: "text" },
      { key: "qty", label: "數量", required: true, type: "number" },
    ],
  },
};
