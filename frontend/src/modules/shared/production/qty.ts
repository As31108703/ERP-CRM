/** 數量一律以字串送出（避免浮點誤差）。整數商品只收正整數；允許小數時最多 4 位。 */
export function isQty(s: string, allowFraction: boolean): boolean {
  const re = allowFraction ? /^\d+(\.\d{1,4})?$/ : /^\d+$/;
  return re.test(s) && Number(s) > 0;
}

/** 顯示用：去掉多餘的小數零，例如 "3.0000" → "3"、"1.50" → "1.5"。 */
export function fmtQty(s: string): string {
  if (!/^-?\d+(\.\d+)?$/.test(s)) return s;
  return s.includes(".") ? s.replace(/\.?0+$/, "") : s;
}

/** 金額輸入（元，最多兩位小數）→ 整數分；格式不對回傳 null。 */
export function dollarsToMinor(s: string): number | null {
  const m = /^(\d+)(?:\.(\d{1,2}))?$/.exec(s.trim());
  if (!m) return null;
  return Number(m[1]) * 100 + Number((m[2] ?? "").padEnd(2, "0"));
}

export function minorToDollars(n: number | null | undefined): string {
  if (n === null || n === undefined) return "";
  const whole = Math.floor(n / 100);
  const frac = n % 100;
  return frac === 0 ? String(whole) : `${whole}.${String(frac).padStart(2, "0").replace(/0$/, "")}`;
}
