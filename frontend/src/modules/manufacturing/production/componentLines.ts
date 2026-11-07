import { matchItems } from "../../shared/production/docApi";
import { erpErrorMessage } from "../../shared/production/errors";
import { isQty } from "../../shared/production/qty";

/** BOM 明細與工單用料的編輯列：元件商品加上幾個數量欄位與「倒扣料」勾選。數量一律是字串。 */
export interface ComponentRow {
  key: string;
  item_id: string | null;
  text: string;
  values: Record<string, string>;
  backflush: boolean;
  invalid: boolean;
  hint?: string;
}

export interface ComponentColumn {
  key: string;
  label: string;
  /** `qty`：大於 0 的數量；`pct`：0 以上的百分比（最多兩位小數）；`text`：文字。 */
  kind: "qty" | "pct" | "text";
}

let counter = 0;
export function blankComponent(columns: ComponentColumn[], defaults: Record<string, string> = {}): ComponentRow {
  counter += 1;
  const values: Record<string, string> = {};
  for (const c of columns) values[c.key] = defaults[c.key] ?? "";
  return { key: `cmp-${counter}`, item_id: null, text: "", values, backflush: true, invalid: false };
}

export function rowsKey(rows: ComponentRow[]): string {
  return JSON.stringify(rows.map((r) => [r.item_id, r.text, r.values, r.backflush]));
}

/** 有內容的列：選了商品、輸入了編號，或有欄位和新列的預設值不同（只帶預設值的空白列不算）。 */
const filled = (r: ComponentRow, defaults: Record<string, string> = {}): boolean =>
  Boolean(r.item_id || r.text.trim() || Object.entries(r.values).some(([k, v]) => v.trim() && v.trim() !== (defaults[k] ?? "").trim()));

/**
 * 輸入了編號或條碼卻沒有選定商品的列，以一次批次查詢完全相符帶入（找不到的標紅，不做模糊比對）。
 * 回傳更新後的列；查詢失敗回傳錯誤訊息。
 */
export async function resolveComponents(rows: ComponentRow[]): Promise<ComponentRow[] | string> {
  const loose = rows.filter((r) => !r.item_id && r.text.trim());
  if (!loose.length) return rows;
  let hits: Awaited<ReturnType<typeof matchItems>>;
  try {
    hits = await matchItems(loose.map((r) => r.text.trim()));
  } catch (err) {
    return erpErrorMessage(err);
  }
  return rows.map((r) => {
    if (r.item_id || !r.text.trim()) return r;
    const hit = hits[r.text.trim()];
    if (hit && !hit.archived) return { ...r, item_id: hit.item_id, invalid: false, hint: undefined };
    return { ...r, invalid: true, hint: hit ? "這個商品已經封存" : "找不到這個編號或條碼" };
  });
}

/**
 * 有內容的列轉成送出的明細：`itemKey` 是商品欄位名稱；數量欄位空白的不送（後端用預設值），
 * 格式不對回傳錯誤訊息。`defaults` 是新列預設帶入的值，只有這些值的空白列略過。
 */
export function componentBody(
  rows: ComponentRow[],
  columns: ComponentColumn[],
  itemKey: string,
  defaults: Record<string, string> = {},
): Record<string, unknown>[] | string {
  const out: Record<string, unknown>[] = [];
  const used = rows.filter((r) => filled(r, defaults));
  for (let i = 0; i < used.length; i++) {
    const r = used[i];
    const n = i + 1;
    if (!r.item_id) return `第 ${n} 列還沒有選定商品，請輸入商品編號或條碼。`;
    const row: Record<string, unknown> = { [itemKey]: r.item_id };
    for (const c of columns) {
      const v = (r.values[c.key] ?? "").trim();
      if (v === "") {
        if (c.kind === "qty") return `第 ${n} 列請填寫「${c.label}」。`;
        continue;
      }
      if (c.kind === "qty" && !isQty(v, true)) return `第 ${n} 列的「${c.label}」要是大於 0 的數字（最多 4 位小數）。`;
      if (c.kind === "pct" && !/^\d+(\.\d{1,2})?$/.test(v)) return `第 ${n} 列的「${c.label}」要是 0 以上的數字（最多兩位小數）。`;
      row[c.key] = v;
    }
    row.backflush = r.backflush;
    out.push(row);
  }
  return out;
}
