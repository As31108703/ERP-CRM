import type { ClientAccounting } from "../../api/types";
import { monthDay } from "../accounting/production/components/bookkeeperApi";

/**
 * 記帳士客戶清單上每家公司的一句話（由後端 `accounting` 欄位組成），例如
 * 「好日子商行：待確認傳票 46、銀行未對 0、11 月已結帳、401（11–12 月）尚未準備，1 月 15 日截止」。
 * 最後結帳的期間、營業稅期的名稱與狀態都用後端給的名稱（`last_locked_label`、`period_label`、`status_label`），
 * 還沒有結帳的期間時不寫那一段；`extra` 每一項以「、{後端名稱} {數量}」接在最後。
 */
export function clientSentence(name: string, a: ClientAccounting): string {
  const parts = [`待確認傳票 ${a.pending_review}`, `銀行未對 ${a.bank_unmatched}`];
  if (a.last_locked_label) parts.push(`${a.last_locked_label}已結帳`);
  let text = `${name}：${parts.join("、")}`;
  if (a.vat) text += `、401（${a.vat.period_label}）${a.vat.status_label}，${monthDay(a.vat.due_date)}截止`;
  for (const e of a.extra ?? []) text += `、${e.label} ${e.count}`;
  return text;
}
