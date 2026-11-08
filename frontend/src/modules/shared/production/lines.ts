import type { EditableLine, ItemMatch } from "../../../api/types";
import { matchItems } from "./docApi";

let counter = 0;

export function blankLine(): EditableLine {
  counter += 1;
  return { key: `ln-${counter}`, item_id: null, text: "", qty: "", unit_price: "", warehouse_id: "", lot_no: "", note: "", invalid: false };
}

/*
 * 明細編輯器共用的商品比對與鍵盤、貼上行為（單據明細 `LineEditor` 與 BOM／工單用料的 `ComponentLines`）。
 * 比對一律以一次批次查詢完全相符帶入，找不到的標紅並保留原文字，不做模糊比對。
 */

/** 輸入了編號或條碼、還沒選定商品的列。 */
interface TypedRow { item_id: string | null; text: string; invalid: boolean; hint?: string }

/** 一個比對結果套到一列：相符而且沒有封存就帶入商品，否則標紅並說明。 */
export function applyMatch(hit: ItemMatch | null | undefined): { item_id: string | null; invalid: boolean; hint: string | undefined; match: ItemMatch | null } {
  if (hit && !hit.archived) return { item_id: hit.item_id, invalid: false, hint: undefined, match: hit };
  return { item_id: null, invalid: true, hint: hit ? "這個商品已經封存" : "找不到這個編號或條碼", match: null };
}

/**
 * 輸入了編號或條碼卻沒有選定商品的列，以一次批次查詢帶入。`extra` 讓呼叫端從相符的商品多帶欄位
 * （例如單據明細的稅別）。回傳更新後的列；查詢失敗時丟出錯誤（由呼叫端顯示後端訊息）。
 */
export async function resolveTypedRows<T extends TypedRow>(rows: T[], extra?: (hit: ItemMatch) => Partial<T>): Promise<T[]> {
  const loose = rows.filter((r) => !r.item_id && r.text.trim());
  if (!loose.length) return rows;
  const hits = await matchItems(loose.map((r) => r.text.trim()));
  return rows.map((r) => {
    if (r.item_id || !r.text.trim()) return r;
    const m = applyMatch(hits[r.text.trim()]);
    return { ...r, item_id: m.item_id, invalid: m.invalid, hint: m.hint, ...(m.match && extra ? extra(m.match) : {}) };
  });
}

/**
 * 貼上的文字是 Excel 的多格（含 Tab 或換行）時，拆成列與欄（每格去掉前後空白、略過空白列）；
 * 只有一格的一般貼上回傳 null（交給瀏覽器照常貼上）。
 */
export function pastedRows(text: string): string[][] | null {
  if (!/[\t\n]/.test(text)) return null;
  return text
    .split(/\r?\n/)
    .filter((r) => r.trim() !== "")
    .map((r) => r.split("\t").map((c) => c.trim()));
}

/**
 * Enter 移到下一格（`[data-cell]`）；已是最後一格時呼叫 `append` 新增一列，畫面更新後移到新列的第一格。
 * `after` 是等畫面更新的函式（Vue 的 `nextTick`）。
 */
export function enterToNextCell(e: KeyboardEvent, root: HTMLElement | null, append: () => void, after: () => Promise<void>): void {
  if (e.key !== "Enter") return;
  e.preventDefault();
  const cells = Array.from(root?.querySelectorAll<HTMLElement>("[data-cell]") ?? []);
  const at = cells.indexOf(e.target as HTMLElement);
  const next = cells[at + 1];
  if (next) {
    next.focus();
    return;
  }
  append();
  void after().then(() => {
    const all = Array.from(root?.querySelectorAll<HTMLElement>("[data-cell]") ?? []);
    all[at + 1]?.focus();
  });
}
