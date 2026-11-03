/** 登入後要回去的頁面：只接受站內路徑，避免被帶到其他網站。 */
export function safeRedirect(value: unknown): string | null {
  if (typeof value !== "string" || !value.startsWith("/") || value.startsWith("//") || value.includes("\\")) return null;
  return value;
}
