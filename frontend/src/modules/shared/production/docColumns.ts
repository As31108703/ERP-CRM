import type { LineColumn } from "../../../api/types";
import type { HeaderField } from "./docConfig";

export const QTY_COLUMN: LineColumn = { key: "qty", label: "數量", kind: "qty" };
export const PRICE_COLUMN: LineColumn = { key: "unit_price", label: "單價（元）", kind: "money" };
export const NOTES_FIELD: HeaderField = { key: "notes", label: "備註", type: "text" };
export const DATE_FIELD: HeaderField = { key: "doc_date", label: "單據日期", type: "date" };

/** 數量字串相減（最多 4 位小數），用於「已出 − 已退」這類上限。 */
export function qtyLeft(total: unknown, used: unknown): number {
  const left = Number(total ?? 0) - Number(used ?? 0);
  return Math.round(left * 10000) / 10000;
}
