import { get } from "../../../api/client";
import type { MigrationReconciliation, MigrationStatus, MigrationStep } from "../../../api/types";

/**
 * 「從舊系統搬資料」的 HTTP（後端 `modules/migration/router.py`）。讀取用 `get`；寫入一律經
 * `store.run`（命令管線；設定開帳日、完成與重新開帳帶 `If-Match-Record`）。問題說明與錯誤訊息
 * 都由後端給（裁定 R-15），這裡不存任何代碼對照。
 */
export const MIGRATION_API = {
  status: "/api/v1/migration/status",
  openingDate: "/api/v1/migration/opening-date",
  skip: "/api/v1/migration/skip",
  unskip: "/api/v1/migration/unskip",
  voidOpeningBatch: "/api/v1/migration/void-opening-batch",
  reconciliation: "/api/v1/migration/reconciliation",
  postOpening: "/api/v1/migration/post-opening",
  complete: "/api/v1/migration/complete",
  reopen: "/api/v1/migration/reopen",
  template: (kind: string) => `/api/v1/migration/templates/${encodeURIComponent(kind)}.xlsx`,
} as const;

/** 精靈最後兩步的 key（不是搬遷種類）。 */
export const RECONCILE = "reconcile";
export const COMPLETE = "complete";

export const fetchStatus = (): Promise<MigrationStatus> => get<MigrationStatus>(MIGRATION_API.status);
export const fetchReconciliation = (): Promise<MigrationReconciliation> => get<MigrationReconciliation>(MIGRATION_API.reconciliation);

/** 精靈的一步：同一個順序數字的搬遷種類（例如「商品」與附屬的「組合商品組成」）。 */
export interface StepGroup {
  /** 順序數字（"2a" → 2）。 */
  n: number;
  /** 這一步的主要種類（順序沒有字母的那一個）。 */
  main: MigrationStep;
  /** 同一步的所有種類（後端的順序）。 */
  kinds: MigrationStep[];
}

/** 依後端的 `order` 把步驟分組：數字相同的是同一步，字母結尾的是附屬種類。 */
export function groupSteps(steps: MigrationStep[]): StepGroup[] {
  const out: StepGroup[] = [];
  for (const step of steps) {
    const n = Number.parseInt(step.order, 10);
    let group = out.find((g) => g.n === n);
    if (!group) {
      group = { n, main: step, kinds: [] };
      out.push(group);
    }
    group.kinds.push(step);
    if (/^\d+$/.test(step.order)) group.main = step;
  }
  return out.sort((a, b) => a.n - b.n);
}

/**
 * 今天（臺北時間）的下個月 1 號，`YYYY-MM-DD`：開帳日從沒設定過時的預設值。
 */
export function nextMonthFirst(now: Date = new Date()): string {
  const parts = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Taipei", year: "numeric", month: "2-digit" }).formatToParts(now);
  const year = Number(parts.find((p) => p.type === "year")?.value);
  const month = Number(parts.find((p) => p.type === "month")?.value);
  const [y, m] = month === 12 ? [year + 1, 1] : [year, month + 1];
  return `${y}-${String(m).padStart(2, "0")}-01`;
}

/** `YYYY-MM-DD` → 「YYYY/M/D」。 */
export function dateText(iso: string | null | undefined): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso ?? "");
  return m ? `${m[1]}/${Number(m[2])}/${Number(m[3])}` : "—";
}
