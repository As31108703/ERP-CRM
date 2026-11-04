import { get, mutate, preference } from "../../../api/client";
import type { ItemMatch } from "../../../api/types";

/** 所有正式版單據一致的 HTTP 形狀（寫入一律經 `mutate`，修改與動作帶 `If-Match-Record`）。 */
export function listDocs<T>(base: string, params: Record<string, string | number | undefined | null> = {}): Promise<{ items: T[]; next_cursor: string | null }> {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  const qs = q.toString();
  return get(qs ? `${base}?${qs}` : base);
}

export function getDoc<T>(base: string, id: string): Promise<T> {
  return get<T>(`${base}/${encodeURIComponent(id)}`);
}

export async function createDoc(base: string, body: unknown): Promise<string> {
  const res = await mutate<{ result: string | null }>("POST", base, body);
  return res.result ?? "";
}

export async function updateDoc(base: string, id: string, rowVersion: number, body: unknown): Promise<string> {
  const res = await mutate<{ result: string | null }>("PATCH", `${base}/${encodeURIComponent(id)}`, body, { recordVersion: rowVersion });
  return res.result ?? id;
}

export async function docVerb(base: string, id: string, verb: string, rowVersion: number, body: unknown = {}): Promise<string> {
  const res = await mutate<{ result: string | null }>("POST", `${base}/${encodeURIComponent(id)}/${verb}`, body, { recordVersion: rowVersion });
  return res.result ?? id;
}

export const MATCH_URL = "/api/v1/inventory/items/match";

/**
 * 以編號或條碼完全相符，一次查出多個商品（不在前端正規化，原字串送出）。
 * 回應 `{matches: {<原字串>: {...} | null}}`。全數字當條碼，其餘當編號。
 */
export async function matchItems(tokens: string[]): Promise<Record<string, ItemMatch | null>> {
  const codes: string[] = [];
  const barcodes: string[] = [];
  for (const t of new Set(tokens)) (/^\d+$/.test(t) ? barcodes : codes).push(t);
  if (codes.length === 0 && barcodes.length === 0) return {};
  const res = await preference<{ matches: Record<string, ItemMatch | null> }>("POST", MATCH_URL, { codes, barcodes });
  return res.matches ?? {};
}
