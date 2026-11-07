/** 統一發票號碼：2 個大寫英文字母加 8 位數字（與後端 `invoice_no_invalid` 的檢查相同格式）。 */
export const INVOICE_NO_RE = /^[A-Z]{2}\d{8}$/;
export const INVOICE_NO_HINT = "發票號碼是 2 個大寫英文字母加 8 位數字，例如 AB12345678。";

export function isInvoiceNo(text: string): boolean {
  return INVOICE_NO_RE.test(text.trim());
}
