/**
 * 匯入批次背景寫入時，精靈重新讀取批次的間隔（毫秒）。放在模組層級的物件裡，
 * 測試可以暫時改短，不必等真的 2 秒。
 */
export const importPoll = { intervalMs: 2000 };
