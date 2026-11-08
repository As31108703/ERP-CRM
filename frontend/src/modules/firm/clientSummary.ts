import type { ClientAccounting } from "../../api/types";
import { monthDay, monthOf } from "../accounting/production/components/bookkeeperApi";

/**
 * 記帳士客戶清單上每家公司的一句話（由後端 `accounting` 欄位組成），例如
 * 「好日子商行：待確認傳票 46、銀行未對 0、11 月已結帳、401（11–12 月）尚未準備，1 月 15 日截止」。
 * 營業稅期的名稱與狀態用後端給的 `period_label`、`status_label`；`extra` 的鍵就是顯示名稱，以「、{名稱} {數量}」接在最後。
 */
export function clientSentence(name: string, a: ClientAccounting): string {
  const parts = [`待確認傳票 ${a.pending_review}`, `銀行未對 ${a.bank_unmatched}`, a.last_locked ? `${monthOf(a.last_locked)}已結帳` : "還沒有月份結帳"];
  let text = `${name}：${parts.join("、")}`;
  if (a.vat) text += `、401（${a.vat.period_label}）${a.vat.status_label}，${monthDay(a.vat.due_date)}截止`;
  for (const [label, count] of Object.entries(a.extra ?? {})) text += `、${label} ${count}`;
  return text;
}

/** 其他待處理（入帳待處理、待回覆的詢問、拖太久的草稿），有才列。 */
export function clientExtras(a: ClientAccounting): string {
  const out: string[] = [];
  if (a.posting_failed) out.push(`入帳待處理 ${a.posting_failed}`);
  if (a.open_questions) out.push(`等客戶回覆的詢問 ${a.open_questions}`);
  if (a.overdue_entries) out.push(`放太久的入帳待處理與草稿 ${a.overdue_entries}`);
  return out.join("、");
}
