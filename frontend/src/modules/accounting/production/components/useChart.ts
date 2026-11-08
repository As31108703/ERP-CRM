import { getCompanyId } from "../../../../api/client";
import type { AccountOut } from "../../../../api/types";
import { fetchAccounts } from "./accountingApi";

/**
 * 同一頁有多個科目選擇器時共用一次科目表讀取（依公司分開）。科目表改過後呼叫 `invalidateChart()`。
 */
let cache: { company: string | null; promise: Promise<AccountOut[]> } | null = null;

export function loadChart(): Promise<AccountOut[]> {
  const company = getCompanyId();
  if (cache && cache.company === company) return cache.promise;
  const promise = fetchAccounts().then((r) => r.items ?? []);
  cache = { company, promise };
  promise.catch(() => {
    if (cache?.promise === promise) cache = null;
  });
  return promise;
}

export function invalidateChart(): void {
  cache = null;
}
