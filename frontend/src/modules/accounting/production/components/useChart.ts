import { getCompanyId } from "../../../../api/client";
import type { AccountOut } from "../../../../api/types";
import { fetchAccounts } from "./accountingApi";

/**
 * 同一頁有多個科目選擇器時共用一次科目表讀取（依公司分開）。快取最多保留 `CHART_TTL_MS`，
 * 別人新增的科目過一下子就看得到；這個畫面自己改了科目表時呼叫 `invalidateChart()` 立刻重讀。
 */
export const CHART_TTL_MS = 60_000;

let cache: { company: string | null; at: number; promise: Promise<AccountOut[]> } | null = null;

export function loadChart(): Promise<AccountOut[]> {
  const company = getCompanyId();
  const now = Date.now();
  if (cache && cache.company === company && now - cache.at <= CHART_TTL_MS) return cache.promise;
  const promise = fetchAccounts().then((r) => r.items ?? []);
  cache = { company, at: now, promise };
  promise.catch(() => {
    if (cache?.promise === promise) cache = null;
  });
  return promise;
}

export function invalidateChart(): void {
  cache = null;
}
