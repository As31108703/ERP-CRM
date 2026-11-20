import { base, MODS } from "./erpDocHarness";
import { C1, roleView } from "./prodHarness";

/** 搬遷的權限（後端 permissions._TABLE，SP6 Task 3）；只加在這幾個測試的 view 上。 */
export const MIG_PERMS = ["migration:read", "migration:master", "migration:inventory", "migration:finance", "migration:complete"];
export const MIG_MODS = [...MODS, "accounting"];

export function migView(modules: string[] = MIG_MODS) {
  const v = roleView("owner", C1, "csrf-view", modules);
  return { ...v, permissions: [...v.permissions, ...MIG_PERMS] };
}

export function step(key: string, label: string, order: string, over: Record<string, unknown> = {}) {
  return { key, label, order, status: "todo", batches: [] as Record<string, unknown>[], skipped: false, requires_module: null, requires_module_label: null, writable: true, reason: null, ...over };
}

/** 後端的狀態名稱（測試用的假名稱加「（後端）」，確認前端照登、不自己對照）。 */
const STEP_LABELS: Record<string, string> = { todo: "還沒做（後端）", done: "完成（後端）", skipped: "已略過（後端）", locked: "還沒開放（後端）" };
const BATCH_LABELS: Record<string, string> = { committed: "已匯入（後端）", committing: "匯入中（後端）", failed: "寫入失敗（後端）", checked: "已檢查（後端）", needs_mapping: "要設定欄位（後端）" };
function labelled(s: ReturnType<typeof step>) {
  return {
    status_label: STEP_LABELS[String(s.status)],
    ...s,
    batches: s.batches.map((b) => ({ status_label: b.voided ? "已作廢（後端）" : BATCH_LABELS[String(b.status)], ...b })),
  };
}

/** 後端 `GET /migration/status` 的形狀（步驟順序與後端 `fields.KINDS` 相同，標籤加「（後端）」以確認照登）。 */
export function migStatus(over: Record<string, unknown> = {}, steps: Record<string, Record<string, unknown>> = {}) {
  const all = [
    step("migration.warehouse", "倉庫", "1"),
    step("migration.item", "商品", "2"),
    step("migration.bundle_line", "組合商品組成", "2a"),
    step("migration.customer", "客戶", "3"),
    step("migration.supplier", "供應商", "4"),
    step("migration.member", "會員", "4a", { requires_module: "retail", requires_module_label: "零售", status: "locked" }),
    step("migration.opening_stock", "期初庫存", "5"),
    step("migration.receivable", "期初應收", "6", { requires_module: "accounting", requires_module_label: "會計" }),
    step("migration.payable", "期初應付", "7", { requires_module: "accounting", requires_module_label: "會計" }),
    step("migration.account", "新增科目", "8a", { requires_module: "accounting", requires_module_label: "會計" }),
    step("migration.account_balance", "科目期初餘額", "8", { requires_module: "accounting", requires_module_label: "會計" }),
    step("reconcile", "核對", "9"),
    step("complete", "完成開帳", "10"),
  ].map((s) => labelled({ ...s, ...(steps[s.key] ?? {}) }));
  return {
    opening_date: "2026-12-01",
    opening_date_locked: false,
    opening_date_reason: null,
    opening_status: "in_progress",
    completed_at: null,
    accounting_enabled: true,
    steps: all,
    row_version: 1,
    opening_version: 3,
    ...over,
  };
}

export function reconciliation(over: Record<string, unknown> = {}) {
  return {
    controls: [{ role: "ar", label: "應收帳款", detail_total: 120000, ledger_amount: 120000, diff: 0, ok: true }],
    debit_total: 500000,
    credit_total: 500000,
    balanced: true,
    suspense_amount: 0,
    stock_summary: [{ warehouse_code: "W1", item_count: 3, qty_total: "12", value_total_minor: 1234550 }],
    ar_aging: [{ bucket: "current", label: "未到期", amount: 120000 }],
    ap_aging: [],
    trial_balance_ok: true,
    blockers: [],
    warnings: [],
    ...over,
  };
}

/** 正式模式、擁有者（含搬遷權限），啟用進銷存與會計。 */
export function migBase(over: Record<string, unknown> = {}, modules: string[] = MIG_MODS) {
  return base("owner", {
    "/api/v1/workspace/view": migView(modules),
    "/api/v1/migration/status": migStatus(),
    ...over,
  });
}

export const PAGE = "/erp/migration";
