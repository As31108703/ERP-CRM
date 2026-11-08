/** 只接受站內路徑（後端給的連結都是 `/erp/...`）；站外網址、`//` 開頭或不是字串的一律回 null（只顯示文字）。 */
export function inAppPath(v: unknown): string | null {
  const s = typeof v === "string" ? v.trim() : "";
  return s && s.startsWith("/") && !s.startsWith("//") ? s : null;
}
