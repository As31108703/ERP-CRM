/**
 * 匯入預檢的問題說明：後端每一列的 `message`（由後端各匯入種類自己的問題定義產生）是主要文字，
 * 前端只在前面加上「第幾列、哪一欄」。後端沒有附說明時，顯示一句通用的話；前端不另存各代碼的範本，
 * 也絕不把代碼本身秀給使用者。
 */
export const GENERIC_PROBLEM = "這一列有問題，請對照原始檔案檢查，修正後重新上傳，或略過這一列。";

export function problemText(row: number, column: string | null, message?: string | null): string {
  const at = column ? `第 ${row} 列（${column}）` : `第 ${row} 列`;
  const text = typeof message === "string" ? message.trim() : "";
  return `${at}：${text || GENERIC_PROBLEM}`;
}
