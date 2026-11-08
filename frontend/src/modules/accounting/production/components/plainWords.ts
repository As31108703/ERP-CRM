/**
 * 員工每天用的畫面（收款、付款、費用、欠款、老闆看板）不得出現的記帳術語。
 * 只供測試檢查頁面文字；不是對照表，不用來改寫任何文字。
 */
export const BOOKKEEPING_WORDS = ["借方", "貸方", "借貸", "分錄", "科目代碼"] as const;

/** 文字中出現的記帳術語（測試用）。 */
export function bookkeepingWordsIn(text: string): string[] {
  return BOOKKEEPING_WORDS.filter((w) => text.includes(w));
}
