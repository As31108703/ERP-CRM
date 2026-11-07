/**
 * 單據提醒：後端的提醒物件是 `{code, label, ...}`，畫面只顯示 `label`（後端自己的白話說明）。
 * 舊格式只給代碼字串、或物件沒有 `label` 時，顯示一句通用提醒；前端不另存代碼對照表，也不顯示代碼本身。
 */
export type DocWarning = string | { code?: string | null; label?: string | null; [k: string]: unknown };

export const GENERIC_WARNING = "系統提醒這張單據有需要留意的地方，請檢查內容後再繼續。";

export function warningText(w: unknown): string {
  if (w && typeof w === "object") {
    const label = (w as { label?: unknown }).label;
    if (typeof label === "string" && label.trim()) return label.trim();
  }
  return GENERIC_WARNING;
}

/** 回應或單據輸出中的提醒清單（不是陣列時當作沒有）。 */
export function warningList(v: unknown): DocWarning[] {
  return Array.isArray(v) ? (v as DocWarning[]) : [];
}
