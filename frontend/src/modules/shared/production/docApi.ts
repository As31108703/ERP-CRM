import { ApiError, get, mutate, preference } from "../../../api/client";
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

/** 後端一次最多比對 1000 個字串；每個輸入同時放進編號與條碼兩邊，所以每批 500 個。 */
const MATCH_CHUNK = 500;
const MATCH_STRING_MAX = 100;

/**
 * 以編號或條碼完全相符，一次查出多個商品。前端不猜是編號還是條碼，也不正規化：
 * 每個原字串同時放進 `codes` 與 `barcodes`，後端先比編號、再比條碼（各自做自己的正規化）。
 * 回應 `{matches: {<原字串>: {...} | null}}`。
 */
export async function matchItems(tokens: string[]): Promise<Record<string, ItemMatch | null>> {
  const unique = [...new Set(tokens)];
  if (unique.some((t) => t.length > MATCH_STRING_MAX)) {
    throw new ApiError(422, "query_invalid", `編號或條碼最多 ${MATCH_STRING_MAX} 個字，請檢查是不是貼錯了。`);
  }
  const out: Record<string, ItemMatch | null> = {};
  for (let i = 0; i < unique.length; i += MATCH_CHUNK) {
    const part = unique.slice(i, i + MATCH_CHUNK);
    try {
      const res = await preference<{ matches: Record<string, ItemMatch | null> }>("POST", MATCH_URL, { codes: part, barcodes: part });
      Object.assign(out, res.matches ?? {});
    } catch (err) {
      if (err instanceof ApiError && err.code === "query_invalid") {
        throw new ApiError(422, err.code, `編號或條碼最多 ${MATCH_STRING_MAX} 個字，請檢查是不是貼錯了。`);
      }
      if (err instanceof ApiError && err.code === "too_many_inputs") {
        throw new ApiError(422, err.code, "一次貼上的商品太多，請分成幾次貼上。");
      }
      throw err;
    }
  }
  return out;
}
