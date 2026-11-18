const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

/** 一段時間的白話：滿一天寫「N 天 M 小時」、滿一小時寫「N 小時」、不到一小時寫「N 分鐘」（都無條件捨去）。 */
function span(ms: number): string {
  if (ms >= DAY) {
    const days = Math.floor(ms / DAY);
    const hours = Math.floor((ms % DAY) / HOUR);
    return hours ? `${days} 天 ${hours} 小時` : `${days} 天`;
  }
  if (ms >= HOUR) return `${Math.floor(ms / HOUR)} 小時`;
  const minutes = Math.floor(ms / MINUTE);
  return minutes >= 1 ? `${minutes} 分鐘` : "不到 1 分鐘";
}

/**
 * 存證期限的倒數：還沒到期是「還有 1 天 20 小時就逾期」、「還有 5 小時就逾期」、「還有 40 分鐘就逾期」；
 * 過了期限是「已逾期 3 小時」。期限是後端給的時間（含時區），`now` 由呼叫端給（測試可固定）。
 */
export function countdownText(deadlineIso: string, now: Date): string {
  const left = new Date(deadlineIso).getTime() - now.getTime();
  if (Number.isNaN(left)) return "";
  return left >= 0 ? `還有 ${span(left)}就逾期` : `已逾期 ${span(-left)}`;
}
