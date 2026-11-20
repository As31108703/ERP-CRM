import type { AuditEntry } from "../../api/types";
import { formatDateTime } from "../../lib/format";
import type { FormField } from "../../ui/FormDialog.vue";
import { ARCHIVE_FIELD, CONTACT_FIELDS, CUSTOMER_FIELDS } from "../crm/fields";
import { COMPANY_FIELDS, MEMBER_FIELDS } from "./fields";

/**
 * 稽核紀錄的白話句子，例如「王小明（代表 大明記帳事務所）修改了客戶『好客商行』的電話」。
 * - 動詞依後端的 `event_kind`：create 新增、update 修改、auth 直接用 `event_label`；transition 與 system
 *   有 `event_label`（命令宣告的動作名稱，例如「封存客戶」）時用它，沒有時寫「變更了…的狀態」等通用說法；
 * - 目標名詞優先用後端登記的 `target_label`，沒有時沿用下方既有的目標種類；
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

/** 目標名詞：後端登記的 `target_label` 優先，其次是既有的目標種類，都沒有時為「資料」。 */
export function targetNoun(kind: string | null, label: string | null = null): string {
  return label || (kind && TARGETS[kind]?.noun) || "資料";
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

/**
 * 系統類事件（切換公司、接受邀請）沒有固定的動詞，依事件本身的目標判斷：
 * 目標是公司本身 → 進入了這家公司；目標是做這件事的人自己（成員）→ 加入了這家公司。
 * 其他情況寫「處理了…」。
 */
function systemPhrase(entry: AuditEntry, target: string): string {
  if (entry.target_kind === "company") return "進入了這家公司";
  if (entry.target_kind === "member" && entry.actor && entry.target_id === entry.actor.id) return "加入了這家公司";
  return `處理了${target}`;
}

/** 句子的述語（主詞之後的部分），例如「修改了客戶『好客商行』的電話」。 */
function predicate(entry: AuditEntry, target: string, name: string | null): string {
  if ((entry.event_kind === "transition" || entry.event_kind === "system") && entry.event_label) {
    return `${entry.event_label}${name ? `『${name}』` : ""}`;
  }
  switch (entry.event_kind) {
    case "auth":
      return entry.event_label ?? "帳號操作";
    case "create":
      return `新增了${target}`;
    case "update": {
      const labels = [...new Set(changedKeys(entry).map((k) => fieldLabel(entry.target_kind, k)))];
      return labels.length ? `修改了${target}的${labels.join("、")}` : `修改了${target}`;
    }
    case "transition":
      return `變更了${target}的狀態`;
    case "system":
      return systemPhrase(entry, target);
    default:
      return `處理了${target}`;
  }
}

/**
 * 主詞：系統身分寫「系統」，有代表的帳號時寫「系統（依王小明上傳的檔案）」；
 * API 金鑰身分寫「API 金鑰『官網』」；其餘是帳號的顯示名稱。
 */
function actorText(entry: AuditEntry): string {
  if (entry.actor_kind === "api_key") {
    return entry.api_key?.name ? `API 金鑰『${entry.api_key.name}』` : "API 金鑰";
  }
  if (entry.actor_kind === "system") {
    const who = entry.on_behalf_of?.display_name;
    return who ? `系統（依${who}上傳的檔案）` : "系統";
  }
  return entry.actor ? entry.actor.display_name || "一位成員" : "系統";
}

/** 平台支援人員（依公司的支援授權）的主詞，例如「平台支援人員 陳大文（依你的授權 #3）」。 */
function supportActor(entry: AuditEntry): string {
  const name = entry.platform_operator?.display_name;
  const grant = entry.support_grant_id ?? null;
  return `平台支援人員${name ? ` ${name}` : ""}${grant !== null ? `（依你的授權 #${grant}）` : ""}`;
}

/** 支援人員查看的單號：後端記在 `changes.doc_no`（有登記單號的單據才有）。 */
function supportDocNo(entry: AuditEntry): string | null {
  const no = entry.changes && typeof entry.changes === "object" ? (entry.changes as Record<string, unknown>).doc_no : null;
  return typeof no === "string" && no ? no : null;
}

/**
 * 平台支援人員的查看與被拒絕（`actor_kind = platform_operator`）：
 * 「平台支援人員 陳大文（依你的授權 #3）查看了出貨單 SH-202701-0012」；被拒絕時
 * 「…試圖查看出貨單 SH-202701-0012，被拒絕」。目標名詞照登後端的 `target_label`，查不到目標時寫「資料」。
 */
function supportSentence(entry: AuditEntry): string {
  const no = supportDocNo(entry);
  const target = `${targetNoun(entry.target_kind, entry.target_label)}${no ? ` ${no}` : ""}`;
  const denied = entry.event === "support.denied";
  return `${supportActor(entry)}${denied ? `試圖查看${target}，被拒絕` : `查看了${target}`}`;
}

/** 平台支援人員的紀錄（查看、被拒絕）。 */
export function isSupportEntry(entry: AuditEntry): boolean {
  return entry.actor_kind === "platform_operator";
}

export function auditSentence(entry: AuditEntry, ctx: AuditContext): string {
  if (isSupportEntry(entry)) return supportSentence(entry);
  const actor = actorText(entry);
  const firm = entry.firm ? `（代表 ${entry.firm.name || ctx.firmName(entry.firm.id) || "記帳事務所"}）` : "";
  const name = entry.target_kind && entry.target_id ? ctx.targetName(entry.target_kind, entry.target_id) : null;
  const target = `${targetNoun(entry.target_kind, entry.target_label)}${name ? `『${name}』` : ""}`;
  return `${actor}${firm}${predicate(entry, target, name)}`;
}

/**
 * 動作篩選選單的文字：有 `event_label`（驗證事件的說明或命令宣告的動作名稱）時一律用它；
 * 否則由這筆紀錄的事件種類與目標組成（例如「修改客戶」）。不含人名、目標名稱與欄位，
 * 同一個 `event` 一定得到同一段文字。
 */
export function actionLabel(entry: AuditEntry): string {
  if (entry.event_label) return entry.event_label;
  const noun = targetNoun(entry.target_kind, entry.target_label);
  switch (entry.event_kind) {
    case "auth":
      return entry.event;
    case "create":
      return `新增${noun}`;
    case "update":
      return `修改${noun}`;
    case "transition":
      return `變更${noun}狀態`;
    case "system":
      return systemPhrase(entry, noun).replace(/了/g, "");
    default:
      return `處理${noun}`;
  }
}

const ISO = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

/** 代碼值換成後端給的白話名稱（`value_labels`，例如角色）；沒有時照原樣。 */
function formatValue(value: unknown, labels: Record<string, string>): string {
  if (value === null || value === undefined || value === "") return "（空白）";
  if (Array.isArray(value)) return value.length ? value.map((v) => (Object.hasOwn(labels, String(v)) ? labels[String(v)] : String(v))).join("、") : "（空白）";
  if (typeof value === "string") return ISO.test(value) ? formatDateTime(value) : value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "（已變更）";
}

/** 變動明細，每個欄位一行：「電話：已變更」「備註：舊 → 新」。 */
export function changeLines(entry: AuditEntry): string[] {
  // 支援人員的紀錄只記路由、授權與單號（句子已經說明），不列成欄位變動
  if (isSupportEntry(entry)) return [];
  const changes = entry.changes;
  if (!changes || typeof changes !== "object") return [];
  return Object.entries(changes).map(([key, value]) => {
    const label = fieldLabel(entry.target_kind, key);
    if (isPersonalChange(value)) return `${label}：已變更`;
    const v = (value ?? {}) as { from?: unknown; to?: unknown };
    const labels = entry.value_labels ?? {};
    return `${label}：${formatValue(v.from, labels)} → ${formatValue(v.to, labels)}`;
  });
}
