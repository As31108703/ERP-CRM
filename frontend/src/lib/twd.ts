/**
 * 新臺幣金額顯示，與後端 backend/src/core/twd.py 的 format_twd 一致。
 * 單據總計以整數元、單價與成本以整數分傳入；只用整數運算，避免浮點誤差。
 */

const GROUP = /\B(?=(\d{3})+(?!\d))/g;

/** 金額必須是安全整數；NaN、小數或超過 2^53 直接丟出 RangeError，不默默顯示成 0（對應後端的 TypeError）。 */
function safeInt(n: number): number {
  if (!Number.isSafeInteger(n)) throw new RangeError(`金額必須是安全整數：${n}`);
  return n;
}

function withSign(negative: boolean, body: string): string {
  return `${negative ? "-" : ""}NT$ ${body}`;
}

/** 元 → "NT$ 1,234"；負數為 "-NT$ 1,234"。非安全整數丟出 RangeError。 */
export function formatTwd(dollars: number): string {
  const value = safeInt(dollars);
  return withSign(value < 0, Math.abs(value).toString().replace(GROUP, ","));
}

/** 分 → "NT$ 12.50"；負數為 "-NT$ 12.50"。非安全整數丟出 RangeError。 */
export function formatCents(cents: number): string {
  const value = safeInt(cents);
  const abs = Math.abs(value);
  const whole = Math.floor(abs / 100).toString().replace(GROUP, ",");
  const frac = String(abs % 100).padStart(2, "0");
  return withSign(value < 0, `${whole}.${frac}`);
}
