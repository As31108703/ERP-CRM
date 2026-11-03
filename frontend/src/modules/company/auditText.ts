import type { AuditEntry } from "../../api/types";
import { formatDateTime } from "../../lib/format";
import type { FormField } from "../../ui/FormDialog.vue";
import { ARCHIVE_FIELD, CONTACT_FIELDS, CUSTOMER_FIELDS } from "../crm/fields";
import { COMPANY_FIELDS, MEMBER_FIELDS } from "./fields";
import { roleLabel } from "./production";

/**
 * 稽核紀錄的白話句子，例如「王小明（代表 大明記帳事務所）修改了客戶『好客商行』的電話」。
 * - 動詞依後端的 `event_kind`：create 新增、update 修改、transition 變更狀態、auth 直接用 `event_label`；
 * - 欄位名稱沿用各頁表單的欄位定義（客戶管理、公司、成員），不另外維護對照表；
 * - 個資欄位後端只記 `{changed: true}`，這裡顯示「已變更」，不顯示內容。
 */

export interface AuditContext {
  /** 事務所名稱（稽核紀錄只有 id 時由頁面查出）；查不到時為 null。 */
  firmName: (firmId: string) => string | null;
  /** 目標的名稱（例如客戶名稱）；查不到或不宜顯示時為 null。 */
  targetName: (kind: string, id: string) => string | null;
}

/** 目標的種類：名稱與欄位定義（欄位來自各頁的表單）。 */
const TARGETS: Record<string, { noun: string; fields: readonly FormField[] }> = {
  customer: { noun: "客戶", fields: CUSTOMER_FIELDS },
  contact: { noun: "聯絡人", fields: CONTACT_FIELDS },
  company: { noun: "公司資料", fields: COMPANY_FIELDS },
  member: { noun: "成員", fields: MEMBER_FIELDS },
  invitation: { noun: "成員邀請", fields: MEMBER_FIELDS },
  engagement: { noun: "記帳委任", fields: [] },
  engagement_invite: { noun: "委任邀請", fields: [] },
  firm: { noun: "記帳事務所", fields: [] },
};

const COMMON_FIELDS: readonly FormField[] = [ARCHIVE_FIELD];

export function targetNoun(kind: string | null): string {
  return (kind && TARGETS[kind]?.noun) || "資料";
}

/**
 * 欄位的中文名稱：先找這種目標的表單欄位；資料表欄位以目標種類為前綴時（例如公司的
 * `company_name`）去掉前綴再找一次。都沒有時回傳「其他資料」。
 */
export function fieldLabel(kind: string | null, key: string): string {
  const fields = [...((kind && TARGETS[kind]?.fields) || []), ...COMMON_FIELDS];
  const direct = fields.find((f) => f.name === key);
  if (direct) return direct.label;
  const prefix = kind ? `${kind}_` : "";
  if (prefix && key.startsWith(prefix)) {
    const stripped = fields.find((f) => f.name === key.slice(prefix.length));
    if (stripped) return stripped.label;
  }
  return "其他資料";
}

/** 個資欄位：後端只記 `{changed: true}`。 */
export function isPersonalChange(value: unknown): boolean {
  return typeof value === "object" && value !== null && (value as Record<string, unknown>).changed === true;
}

function changedKeys(entry: AuditEntry): string[] {
  return entry.changes && typeof entry.changes === "object" ? Object.keys(entry.changes) : [];
}

export function auditSentence(entry: AuditEntry, ctx: AuditContext): string {
  const actor = entry.actor ? entry.actor.display_name || "一位成員" : "系統";
  const firm = entry.firm ? `（代表 ${entry.firm.name || ctx.firmName(entry.firm.id) || "記帳事務所"}）` : "";
  const who = `${actor}${firm}`;
  if (entry.event_kind === "auth") return `${who}${entry.event_label ?? "帳號操作"}`;
  const name = entry.target_kind && entry.target_id ? ctx.targetName(entry.target_kind, entry.target_id) : null;
  const target = `${targetNoun(entry.target_kind)}${name ? `『${name}』` : ""}`;
  switch (entry.event_kind) {
    case "create":
      return `${who}新增了${target}`;
    case "update": {
      const labels = [...new Set(changedKeys(entry).map((k) => fieldLabel(entry.target_kind, k)))];
      return labels.length ? `${who}修改了${target}的${labels.join("、")}` : `${who}修改了${target}`;
    }
    case "transition":
      return `${who}變更了${target}的狀態`;
    default:
      return `${who}處理了${target}`;
  }
}

const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

function formatValue(key: string, value: unknown): string {
  if (value === null || value === undefined || value === "") return "（空白）";
  if (Array.isArray(value)) return value.length ? value.map((v) => (key === "roles" ? roleLabel(String(v)) : String(v))).join("、") : "（空白）";
  if (typeof value === "string") return ISO.test(value) ? formatDateTime(value) : value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "（已變更）";
}

/** 變動明細，每個欄位一行：「電話：已變更」「備註：舊 → 新」。 */
export function changeLines(entry: AuditEntry): string[] {
  const changes = entry.changes;
  if (!changes || typeof changes !== "object") return [];
  return Object.entries(changes).map(([key, value]) => {
    const label = fieldLabel(entry.target_kind, key);
    if (isPersonalChange(value)) return `${label}：已變更`;
    const v = (value ?? {}) as { from?: unknown; to?: unknown };
    return `${label}：${formatValue(key, v.from)} → ${formatValue(key, v.to)}`;
  });
}
