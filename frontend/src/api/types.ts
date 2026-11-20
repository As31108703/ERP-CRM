/** 後端回應型別。只列出前端骨架用得到的欄位，其餘集合以索引簽章保留。 */

export interface ErrorBody {
  error: { code: string; message: string; retry_after_ms?: number; detail?: Record<string, unknown> };
}

export interface WorkspaceSnapshot {
  generation_id: string;
  version: number;
  industry: string;
  company_name: string;
  modules: string[];
  template_version?: number;
  schema_version?: number;
  currency?: "SIM";
  simulation?: true;
  real_finance?: false;
  [collection: string]: unknown;
}

export interface WorkspaceView {
  workspace: WorkspaceSnapshot | null;
  csrf: string;
  version: number;
  retention_hours?: number | null;
  expires_at?: string | null;
  /** 後端 report(w)：`*_minor` 金額、`gross_profit_basis` 與選用的 `administration` 計數。 */
  report?: Record<string, unknown> | null;
}

export interface Template {
  id: string;
  name: string;
  purpose: string;
  modules: string[];
  version: number;
  sample?: unknown;
  terminology?: Record<string, string>;
  module_dependencies?: Record<string, string[]>;
  default_config?: Record<string, unknown>;
}

export interface TemplatesResponse {
  items: Template[];
  defaults: {
    industry: string;
    company_name: string;
    modules?: string[] | null;
    public_demo: boolean;
    auto_setup?: boolean;
    retention_hours: number | null;
  };
}

export interface TargetRef {
  module: string;
  kind: string;
  id: string;
}

/** 操作提示（F§2 Operation hints）。 */
export interface Readiness {
  summary: string;
  blockers: { message: string; target: TargetRef }[];
}

/** 待處理工作（F§2 Pending work queue）；attention 排在前面。 */
export interface QueueItem {
  id: string;
  target: TargetRef;
  title: string;
  description: string;
  priority: "attention" | "next";
  label: string;
}

/** 角色卡（F§5）：模組啟用才出現；target 為該種類第一筆符合的紀錄。 */
export interface RoleCard {
  id: string;
  label: string;
  module: string;
  count: number;
  unit: string;
  description: string;
  target?: TargetRef | null;
}

/** 角色流程：步驟只會開啟頁面。後端可回 `{module, label}` 或單純的模組字串。 */
export interface RoleFlow {
  id?: string;
  title: string;
  description?: string;
  steps: ({ module: string; label?: string } | string)[];
}

export interface RoleModel {
  available: boolean;
  cards: RoleCard[];
  flow: RoleFlow | null;
}

export type RoleViewId = "owner" | "sales" | "operations" | "administration";

export interface Workbench {
  readiness: Record<string, Readiness>;
  queue: QueueItem[];
  roles: Partial<Record<RoleViewId, RoleModel>>;
}

/** GET /api/v1/workbench/search：只含已啟用模組的紀錄。 */
export interface SearchItem {
  module: string;
  kind: string;
  id: string;
  title: string;
  description: string;
  status_label?: string | null;
}

export interface SearchResponse {
  total: number;
  items: SearchItem[];
}

/** GET /api/v1/workbench/first-run：三項上手進度與起點路線（F§4）。 */
export interface FirstRunItem {
  id: string;
  label: string;
  done: boolean;
}

export interface FirstRunRoute {
  module: string;
  title: string;
  description: string;
  action: string;
}

export interface FirstRun {
  progress: FirstRunItem[];
  route: FirstRunRoute | null;
  /** 可用的教學路線數；0 代表沒有。 */
  learning_available?: number;
}

/** 寫入命令的一般回應：`result` 為新紀錄 id 或 null，其餘為 view 欄位。 */
export interface MutationResult extends Partial<WorkspaceView> {
  result: string | null;
  replayed?: boolean;
  receipt?: { version: number };
  /**
   * 只回一次的值（SP5 R-11：例如新建 API 金鑰的 `key`、webhook 密鑰的 `secret`）：只在第一次執行時出現，
   * 重送（`replayed: true`）時沒有。前端只放在元件的區域狀態，不寫入任何儲存。
   */
  reveal?: Record<string, string>;
}

/** 流程教學（Task 17 端點）。 */
export type LearningPathId = "sales" | "manufacturing" | "service";
export type LearningScope = "lesson" | "workspace";

/** 讀值；node 為所屬的流程示意圖節點 id（對應 `path.nodes`），不屬於任何節點時為 null。 */
export interface LearningFact {
  label: string;
  value: string;
  node: string | null;
}

export interface LearningCheckpoint {
  action: string;
  payload: Record<string, unknown>;
  result: string;
  version: number;
}

export interface LearningSession {
  id: string;
  path: LearningPathId;
  run_id: string;
  active: boolean;
  paused: boolean;
  scope: LearningScope;
  compact: boolean;
  quiz_choice: 0 | 1 | 2 | null;
  selected_step: string | null;
  created_at: string;
  updated_at: string;
}

export interface LearningStepEval {
  id: string;
  complete: boolean;
  evidence_text: string;
  checkpoint: LearningCheckpoint | null;
}

export interface LearningEvaluation {
  steps: LearningStepEval[];
  /** 第一個未完成步驟；全部完成時等於步驟數。 */
  next_index: number;
  complete: boolean;
}

export interface LearningSnapshot {
  version: number;
  result: string;
  rows: { label: string; before: string; after: string; node: string | null }[];
}

export interface LearningStepDef {
  id: string;
  action: string;
  title: string;
  body: string;
  change: string;
  nav: string;
  node: string;
}

export interface LearningPathDef {
  id: LearningPathId;
  title: string;
  subtitle: string;
  modules: string[];
  headline: string;
  intro: string;
  outcome: string;
  nodes: string[];
  steps: LearningStepDef[];
  quiz: { question: string; choices: string[]; answer: number; explanation: string };
}

export interface LearningDetail {
  path: LearningPathDef;
  session: LearningSession | null;
  evaluation: LearningEvaluation;
  /** 只針對 next_index 那一步；兩者恰有一個非 null。 */
  preview: { text: string | null; blocked_reason: string | null };
  facts: Record<LearningScope, LearningFact[]>;
  snapshots: Record<string, LearningSnapshot>;
}

export interface LearningListing {
  available_paths: LearningPathId[];
  sessions: { path: LearningPathId; run_id: string; confirmed: number; total: number }[];
  active: LearningPathId | null;
  /** 全部路線與所需模組；available 表示目前工作區的模組是否齊全。 */
  paths: { id: LearningPathId; title: string; modules: string[]; available: boolean }[];
}

export type LearningViewPatch = Partial<Pick<LearningSession, "paused" | "scope" | "compact" | "quiz_choice" | "selected_step">>;

/** 新手引導（`GET /api/v1/guide` 與四個偏好寫入端點的回應）。 */
export type GuideMode = "guided" | "full";
export type GuideStage = "setup" | "choose" | "flow" | "done";

export interface GuideFlowOption {
  id: string;
  title: string;
  modules: string[];
}

/**
 * 一個引導步驟：`module` 是模組鍵（決定前往哪一頁），`kind` 是紀錄種類（正式模式是前端的路由名稱，
 * 例如 `erp-pur-orders`），文案由後端提供。
 */
export interface GuideStepView {
  id: string;
  stage: "setup" | "flow";
  title: string;
  body: string;
  /** 「建立工作區」這類沒有自己模組頁的步驟為 null。 */
  module: string | null;
  kind: string | null;
  done: boolean;
  /** 步驟附帶的範例檔下載網址（正式模式的門市銷售匯入）；沒有時不出現。 */
  sample?: string;
}

export interface Guide {
  mode: GuideMode;
  stage: GuideStage;
  flow: string | null;
  available_flows: GuideFlowOption[];
  steps: GuideStepView[];
  /** 第一個未完成步驟的 id；`choose`／`done` 時為 null。 */
  current: string | null;
  setup_total: number;
  setup_done: number;
  flow_total: number;
  flow_done: number;
  /** 正式模式：開帳月已過完但還沒結算時為 true，首頁顯示月底成本結算提示（不列入引導步驟）。 */
  cost_close_hint?: boolean;
}

// ── 正式模式：健康檢查、帳號與公司（後端 /api/health、/api/v1/auth、/api/v1/company） ──

export type AppMode = "simulation" | "production";
export type Deployment = "cloud" | "self_hosted";

/** `/api/health`：只有正式模式才帶 `mode` 與 `deployment`；沒有這兩個欄位即為模擬模式。 */
export interface HealthResponse {
  name?: string;
  version?: string;
  simulation?: boolean;
  currency?: string;
  mode?: AppMode;
  deployment?: Deployment;
  /** 正式模式：背景工作程序的心跳是否正常；false 時匯入與成本結算會停在排隊中。 */
  worker_ok?: boolean;
}

export interface AuthAccount {
  id: string;
  email: string;
  display_name: string;
  email_verified: boolean;
  totp_enabled: boolean;
}

export interface CompanySummary {
  id: string;
  name: string;
  tax_id: string | null;
  roles: string[];
  /** 與 `roles` 同順序的白話名稱（後端定義，例如「老闆」）。 */
  role_labels?: string[];
  [extra: string]: unknown;
}

/** 登入、`/auth/me` 與以邀請建立帳號的回應：帳號、csrf、可進入的公司與事務所。 */
export interface SessionPayload {
  account: AuthAccount;
  csrf: string;
  /** 工作階段的 id（不是權杖）；pending 依此判斷是不是同一個工作階段送出的。 */
  session_id?: string;
  companies: CompanySummary[];
  firms: FirmSummary[];
  active_company_id: string | null;
}

export interface CompanyInfo {
  id: string;
  name: string;
  tax_id: string | null;
  industry: string;
}

/** 正式模式的 `GET /api/v1/workspace/view`：沒有快照、版本號與報表。 */
export interface ProductionView {
  mode: "production";
  company: CompanyInfo;
  roles: string[];
  /** 與 `roles` 同順序的白話名稱（後端定義）。 */
  role_labels?: string[];
  permissions: string[];
  modules: string[];
  guide: unknown;
  csrf: string;
  /** 依角色預設展開的選單分組（後端算好，例如記帳士與會計是 ["accounting"]）。 */
  nav_open_groups?: string[];
  /** 依公司資料決定要不要出現的選單項目（後端算好，例如有未封存的通路帳號時含 `channel_accounts`）。 */
  nav_features?: string[];
}

// ── 正式模式：公司、成員、事務所、委任、稽核與客戶管理 ──

/** `/auth/me` 的 firms：帳號為有效成員的記帳事務所。 */
export interface FirmSummary {
  id: string;
  name: string;
  tax_id: string | null;
  role: "firm_owner" | "firm_staff";
}

export interface CompanyMember {
  account_id: string;
  email: string;
  display_name: string;
  roles: string[];
  /** 與 `roles` 同順序的白話名稱（後端定義）。 */
  role_labels?: string[];
  joined_at: string;
}

/** 可以指派的角色（`GET /company/members` 的 `role_options`，後端依部署決定）。 */
export interface RoleOption {
  value: string;
  label: string;
  /** 這個角色能做什麼的一句話。 */
  hint: string;
}

export interface CompanyInvitation {
  id: string;
  email: string;
  roles: string[];
  /** 與 `roles` 同順序的白話名稱（後端定義）。 */
  role_labels?: string[];
  created_at: string;
  expires_at: string;
}

/** 發起方的委任邀請寄出紀錄：對方接受之前只看得到自己填的 email。 */
export interface OutgoingInvite {
  invite_id: string;
  invitee_email: string;
  sent_at: string;
  status: "pending" | "accepted" | "revoked";
}

export interface CompanyEngagement {
  id: string;
  firm: { id: string; name: string; tax_id: string | null };
  status: "pending" | "active" | "declined" | "ended";
  initiated_by: "company" | "firm";
  created_at: string;
  activated_at: string | null;
  ended_at: string | null;
}

export interface FirmMember {
  account_id: string;
  email: string;
  display_name: string;
  role: "firm_owner" | "firm_staff";
  /** 角色的白話名稱（後端定義）。 */
  role_label?: string;
  joined_at: string;
}

export interface FirmDetail {
  firm: { id: string; name: string; tax_id: string | null; created_at: string };
  role: "firm_owner" | "firm_staff";
  members: FirmMember[];
  invitations?: { id: string; email: string; created_at: string; expires_at: string }[];
}

export interface FirmClient {
  engagement_id: string;
  company_id: string;
  name: string;
  tax_id: string | null;
  engagement_status: "pending" | "active";
  initiated_by: "company" | "firm";
  created_at: string;
  activated_at: string | null;
  assignees?: string[];
  /** 會計待處理（SP3 Task 20；公司沒有啟用會計時沒有）。 */
  accounting?: ClientAccounting | null;
}

/** 客戶清單的排序與分頁（帶 `page` 時後端每頁 20 家；`sorts` 是可選的排序與名稱，由後端給）。 */
export interface FirmClientsPaging {
  page: number;
  pages: number;
  sort: string;
  sorts: { value: string; label: string }[];
}

/** 稽核紀錄一筆（白話句子由前端組成）。 */
export interface AuditEntry {
  at: string;
  actor: { id: string; display_name: string } | null;
  /** `system` 為背景工作、`api_key` 為外部系統以 API 金鑰呼叫（兩者 `actor` 都是 null）；舊版後端沒有這個欄位。 */
  actor_kind?: "account" | "system" | "api_key" | "platform_operator";
  /** 系統身分代表的帳號（例如上傳檔案的人）。 */
  on_behalf_of?: { id: string; display_name: string } | null;
  /** API 金鑰身分的金鑰（金鑰名稱是句子的主詞）。 */
  api_key?: { id: string; name: string } | null;
  /** 平台支援人員（`actor_kind = platform_operator`，依公司的支援授權查看資料）。 */
  platform_operator?: { id: string; display_name: string } | null;
  /** 平台支援人員依據的支援授權編號。 */
  support_grant_id?: number | null;
  firm: { id: string; name: string | null } | null;
  event: string;
  event_kind: string | null;
  /** 驗證事件的固定說明，或命令宣告的白話動作名稱（例如「封存客戶」）；沒有時為 null。 */
  event_label: string | null;
  target_kind: string | null;
  /** 後端登記的目標名詞（`audit.register_target`）；未登記時為 null。 */
  target_label: string | null;
  target_id: string | null;
  changes: Record<string, unknown> | null;
  /** `changes` 裡代碼值的白話名稱（後端定義，例如角色 `{owner: "老闆"}`）。 */
  value_labels?: Record<string, string>;
  ip: string | null;
  user_agent: string | null;
}

/** 正式模式的客戶或聯絡人（`GET /crm/records`）。 */
export interface CrmRecord {
  id: string;
  name: string | null;
  customer_id: string | null;
  email: string | null;
  phone: string | null;
  notes: string | null;
  collection: string;
  row_version: number;
  archived_at: string | null;
  updated_at: string;
  [field: string]: unknown;
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

// ── 正式版進銷存（子專案 2） ──

export interface FlowStep {
  kind: string;
  id: string | null;
  doc_no: string | null;
  label: string;
  state: "done" | "partial" | "pending";
  progress: string | null;
}

export interface DocVoid {
  allowed: boolean;
  reason: string | null;
  alternative: { kind: string | null; verb?: string | null; label: string } | null;
}

/** 單據明細的共同鍵（`docs.header_out`）；各單據另有自己的欄位。 */
export interface DocOut {
  id: string;
  kind: string;
  doc_no: string;
  doc_date: string;
  status: string;
  row_version: number;
  notes: string | null;
  lines: Record<string, unknown>[];
  flow: FlowStep[];
  void: DocVoid;
  next_action: { verb: string; label: string } | null;
  /** 主要動作以外、目前身分可以執行的動作（後端已過濾）。 */
  secondary_actions?: { verb: string; label: string }[];
  /** 由這張單據建立下游單據（例如工單的領料、完工入庫；後端已過濾）。 */
  create_actions?: CreateAction[];
  /** 狀態名稱（後端自己的狀態定義）。 */
  status_label?: string | null;
  [field: string]: unknown;
}

export type ItemType = "goods" | "material" | "semi" | "finished" | "service" | "bundle";
export type TaxType = "taxable" | "zero_rated" | "exempt";
export type Replenish = "buy" | "make" | "subcontract";

export interface ItemOut {
  id: string;
  code: string;
  barcode: string | null;
  name: string;
  spec: string | null;
  category: string | null;
  item_type: ItemType;
  /** 後端依自己的商品種類定義輸出的名稱。 */
  item_type_label?: string | null;
  replenish: Replenish | null;
  stock_unit: string;
  purchase_unit: string;
  purchase_factor: number;
  allow_fraction: boolean;
  tax_type: TaxType;
  sale_price_minor: number;
  wholesale_price_minor: number | null;
  /** 最近進價，系統更新、不能寫入；只有 cost:read 的角色才有。 */
  purchase_price_minor?: number | null;
  lot_tracked: boolean;
  shelf_life_days: number | null;
  safety_stock?: string;
  reorder_point?: string;
  default_supplier_id?: string | null;
  /** 只有單筆讀取（`GET items/{id}`）才有。 */
  bundle_lines?: { component_item_id: string; code: string | null; name: string | null; qty: string }[];
  row_version: number;
  archived_at: string | null;
}

export interface ItemMatch {
  item_id: string;
  item_type: string;
  tax_type: string;
  archived: boolean;
}

export interface WarehouseOut {
  id: string;
  code: string;
  name: string;
  kind: "warehouse" | "store" | "subcontractor";
  nettable: boolean;
  row_version: number;
  archived_at: string | null;
}

export interface BankAccount {
  bank_code: string;
  account_no: string;
}

/** 客戶與供應商共用的交易資料（`profile_out`）。 */
export interface TradeProfile {
  party_id: string;
  collection: string;
  code: string;
  tax_id: string | null;
  invoice_title: string | null;
  billing_address: string | null;
  shipping_address: string | null;
  payment_terms: "cash" | "monthly";
  terms_days: number;
  price_includes_tax: boolean;
  default_warehouse_id: string | null;
  bank_accounts: BankAccount[];
  row_version: number;
}

export interface SupplierOut {
  id: string;
  name: string;
  phone: string | null;
  email: string | null;
  notes: string | null;
  profile: TradeProfile | null;
  row_version: number;
  archived_at: string | null;
}

export type ChannelKind = "shopee" | "momo_supplier" | "momo_store" | "pchome_24h" | "website";

export interface ChannelAccountOut {
  id: string;
  kind: ChannelKind;
  /** 後端依自己的通路定義輸出的名稱。 */
  kind_label?: string | null;
  display_name: string;
  external_shop_id: string | null;
  default_warehouse_id: string | null;
  row_version: number;
  archived_at: string | null;
}

/** 公司資料「啟用模組」的一列（`GET /api/v1/company/modules`），文字都由後端給。 */
export interface CompanyModule {
  key: string;
  label: string;
  description: string;
  enabled: boolean;
  status_label: string;
  can_enable: boolean;
  reason: string | null;
  notice: string | null;
  confirm: string | null;
  next: { label: string; to: string; explanation: string } | null;
}

export interface ErpSettings {
  opening_date: string;
  row_version: number;
  opening_date_locked: boolean;
}

export interface EditableLine {
  key: string;
  item_id: string | null;
  item_type?: string | null;
  tax_type?: string | null;
  /** 商品欄顯示與貼上的原文字。 */
  text: string;
  qty: string;
  unit_price: string;
  warehouse_id: string;
  lot_no: string;
  note: string;
  /** 銷貨退回的折讓金額（元），只用在退回單。 */
  allowance?: string;
  invalid: boolean;
  hint?: string;
}

export interface LineColumn {
  key: "qty" | "unit_price" | "note" | "allowance";
  label: string;
  kind?: "qty" | "money" | "text";
}

// ── 正式版製造（子專案 2B） ──

/** 由工單建立下游單據的動作（後端已依目前身分過濾）。`kind` 是新單據的種類，例如 `mfg_fg_receipt`。 */
export interface CreateAction {
  kind: string;
  label: string;
}

export interface BomLineOut {
  id?: string;
  line_no?: number;
  component_item_id: string;
  code?: string | null;
  name?: string | null;
  unit?: string | null;
  qty: string;
  scrap_pct: string;
  backflush: boolean;
  notes: string | null;
}

/** `GET /api/v1/manufacturing/boms/{id}`；清單列是同樣的表頭（沒有 `lines`）。 */
export interface BomOut {
  id: string;
  item_id: string;
  item_code?: string | null;
  item_name?: string | null;
  item_unit?: string | null;
  version: number;
  base_qty: string;
  status: string;
  status_label?: string | null;
  notes: string | null;
  activated_at?: string | null;
  row_version: number;
  lines?: BomLineOut[];
  next_action?: { verb: string; label: string } | null;
  secondary_actions?: { verb: string; label: string }[];
}

export interface BomListRow {
  id: string;
  item_id: string;
  item_code?: string | null;
  item_name?: string | null;
  version: number;
  status: string;
  status_label?: string | null;
}

/** BOM 展開的節點；`estimated_*` 只在有 `cost:read` 時出現。 */
export interface ExplodeNode {
  item_id: string;
  code: string;
  name: string;
  unit: string;
  qty: string;
  level: number;
  bom_id: string | null;
  bom_version: number | null;
  children: ExplodeNode[];
  estimated_unit_cost_minor?: number | null;
  estimated_source?: string | null;
}

export interface ExplodeTotal {
  item_id: string;
  code: string;
  name: string;
  unit: string;
  qty: string;
  estimated_minor?: number | null;
}

export interface ExplodeResult {
  root: ExplodeNode;
  totals: ExplodeTotal[];
}

/** 工單用料（`mfg_wo_material`）。 */
export interface WoMaterialOut {
  id: string;
  line_no?: number;
  item_id: string;
  item_code?: string | null;
  item_name?: string | null;
  unit?: string | null;
  line_qty: string;
  base_qty: string;
  scrap_pct: string;
  backflush: boolean;
  required_qty: string;
  issued_qty: string;
  returned_qty: string;
  sent_qty: string;
  notes?: string | null;
  /** 這張工單領出、還沒退回的批號與可退量（不是批號商品或委外工單時是空清單）。 */
  returnable_lots?: ReturnableLot[];
}

export interface ReturnableLot { lot_no: string | null; qty: string }

/** MRP 建議的一列（`GET /api/v1/manufacturing/mrp/runs/latest`）。`kind` 是補貨方式：`buy`、`make`、`subcontract`。 */
export interface MrpLine {
  id: string;
  kind: string;
  /** 種類的白話名稱（後端的補貨方式名稱） */
  kind_label?: string | null;
  item_id: string;
  code?: string | null;
  name?: string | null;
  unit?: string | null;
  qty: string;
  due_date: string | null;
  release_date: string | null;
  late: boolean;
  supplier_id?: string | null;
  supplier_name?: string | null;
  reason: string;
  /** 還沒下達或確認的草稿（不計入供給），只提示。 */
  drafts: { kind: string; doc_no: string }[];
  /** 已轉成的單據；`kind` 是單據種類（例如 `pur_order`、`mfg_work_order`）。 */
  converted: { kind: string; id: string; doc_no: string } | null;
}

export interface MrpRun {
  id: string;
  run_at: string;
  run_by_name?: string | null;
  /** 計算後公司又有新的異動（庫存或訂單變了）。 */
  stale: boolean;
  lines: MrpLine[];
}

/** 工單成本的四欄（金額皆為分）。 */
export interface CostColumns {
  material: number;
  labor: number;
  overhead: number;
  subcontract: number;
}

/** 成本結算預覽的工單成本列（`preview.work_orders`）。 */
export interface WoCostRow {
  work_order_id: string;
  doc_no: string;
  item_id?: string;
  item_name?: string | null;
  open: CostColumns;
  in: CostColumns;
  out: CostColumns;
  loss_minor: number;
  end: CostColumns;
  fg_qty?: string;
  hours?: string;
  /** 本月沒有完工入庫而轉為生產損失時的說明（後端文字）。 */
  notice?: string | null;
}

export interface CostAllocation {
  basis: "hours" | "material" | null;
  notice: string | null;
}

/** 成本結算檢查的製造部分（`checks.manufacturing`）。 */
export interface CostChecksManufacturing {
  enabled: boolean;
  conversion_defaults: { labor_minor: number; overhead_minor: number } | null;
  wip_open: { work_order_id: string; doc_no: string; item_name?: string | null }[];
  subcontract_fee_missing: { fg_receipt_id: string; doc_no: string; work_order_no?: string | null }[];
}

/** 在製品明細帳的一列（`GET /api/v1/manufacturing/wip-ledger`，只列已結算月份）。`open`、`out`、`end` 可能是四欄或合計。 */
export interface WipLedgerRow {
  yyyymm: string;
  work_order_id: string;
  doc_no: string;
  item_name?: string | null;
  open: CostColumns;
  in: CostColumns;
  out: CostColumns;
  loss_minor: number;
  end: CostColumns;
}

/** 生產日報表（`GET /api/v1/manufacturing/daily-report`）。 */
export interface DailyMaterial {
  item_id: string;
  name: string;
  qty: string;
  unit?: string | null;
}

export interface DailyReportRow {
  work_order_id: string;
  doc_no: string;
  item_id: string;
  item_name: string;
  issued: DailyMaterial[];
  /** 委外工單發料到協力廠（`subcontract_out`）。 */
  sent: DailyMaterial[];
  returned: DailyMaterial[];
  fg_qty: string;
  labor_hours: string | null;
}

export interface DailyReport {
  days: { date: string; rows: DailyReportRow[] }[];
  /** 報表的欄位說明（後端 `daily_report.FOOTNOTE`，XLSX 最後一列同一句）。 */
  footnote: string | null;
}

/* ── 會計（SP3）──────────────────────────────────────────── */

/** 科目表的一列（`GET /api/v1/accounting/accounts` 的 `items`；後端 `api.chart` 加上餘額）。 */
export interface AccountOut {
  id: string;
  code: string;
  name: string;
  parent_id: string | null;
  category: string;
  /** 類別的白話名稱（後端定義；前端不另存對照表）。 */
  category_label?: string | null;
  normal_side: "debit" | "credit";
  /** 方向的白話名稱（後端定義）。 */
  normal_side_label?: string | null;
  /** 這個科目的正常餘額方向能不能改（加入的標準科目、還沒有傳票；後端判斷）。 */
  normal_side_editable?: boolean;
  postable: boolean;
  /** 能不能在這個科目底下新增細項（銀行帳戶、通路帳號專用的科目不行；後端判斷）。 */
  allows_children: boolean;
  system_roles: string[];
  system_role: string | null;
  cost_class: string | null;
  requires_party: boolean;
  explanation: string | null;
  archived: boolean;
  /** 官方科目表的代碼；有值時名稱不能改。 */
  template_code?: string | null;
  /** 目前餘額（整數元）。 */
  balance?: number;
  /** 修改與封存送 `If-Match-Record` 用。 */
  row_version?: number;
}

/** 官方科目表中尚未加入的科目（`GET /api/v1/accounting/accounts/standard?q=`）。 */
export interface StandardAccountOut {
  code: string;
  name: string;
  level?: number;
}

/** 銀行帳戶（`GET /api/v1/accounting/bank-accounts`）。 */
export interface BankAccountOut {
  id: string;
  bank_code: string;
  branch_code: string | null;
  /** 後端只留數字。 */
  account_no: string;
  display_name: string;
  account_id: string;
  /** 自動建立的科目代碼與名稱（例如 1113-01）。 */
  account_code?: string | null;
  opening_date: string | null;
  archived_at: string | null;
  row_version: number;
}

/** 會計設定（`GET /api/v1/accounting/settings`）。 */
export interface AccSettingsOut {
  coa_template: string;
  coa_template_label?: string | null;
  fiscal_start_month: number;
  vat_cycle: string;
  require_review_before_close: boolean;
  opening_skipped: boolean;
  row_version: number;
  fiscal_year_locked: boolean;
  vat_cycle_locked: boolean;
  /** 營業稅申報人資料（401 申報書檔與媒體檔的表頭；沒填是 null）。 */
  vat_tax_registration_no?: string | null;
  vat_county_code?: string | null;
  vat_county_label?: string | null;
  vat_filer_mode?: string | null;
  vat_filer_mode_label?: string | null;
  vat_filer_id?: string | null;
  vat_filer_name?: string | null;
  vat_filer_phone_area?: string | null;
  vat_filer_phone?: string | null;
  vat_filer_phone_ext?: string | null;
  vat_agent_registration_no?: string | null;
}

/** 工作流程卡片的一步（月結、營業稅、年結、開帳）。 */
export interface WorkflowStep {
  key: string;
  title: string;
  why: string;
  status: "done" | "todo" | "blocked" | "warn";
  /** 狀態的白話名稱（後端一律提供；前端不存狀態名稱表）。 */
  status_label: string;
  required: boolean;
  summary: string;
  fix?: { label: string; to: string } | null;
  /** 這一步沒通過或要提醒的原因（月結），有 `link` 的可以點過去處理。 */
  reasons?: CloseReason[];
  /** 需要勾選「日後處理」的提醒（月結第 1 步的業務草稿）；沒有就是 null。 */
  ack?: CloseAck | null;
}

/* ── 會計 SP3 Task 8：傳票、入帳待處理、期初餘額 ─────────────── */

/** 後端給的按鈕（依權限算好）：`label` 是按鈕文字；`to` 有值時是站內連結，不送命令。 */
export interface AccAction {
  verb: string;
  label: string;
  to?: string | null;
  /** 按下後面板上的說明（例如沖回日期怎麼決定），由後端依實際規則提供。 */
  hint?: string | null;
  /** 這個動作的日期是固定的（例如開帳傳票只能在開帳日沖回）：不讓使用者選日期，`YYYY-MM-DD`。 */
  fixed_date?: string | null;
  /** 下載類的動作：下載檔名（後端給，例如帶公司統一編號）。 */
  file_name?: string | null;
}

/** 後端的提醒（`{code, label}`），畫面只顯示 `label`。 */
export interface AccWarning {
  code: string;
  label: string;
}

/** 傳票清單的一列（`GET /api/v1/accounting/vouchers`）。 */
export interface VoucherListItem {
  id: string;
  /** 草稿沒有單號。 */
  doc_no: string | null;
  voucher_date: string;
  period: string;
  kind: string;
  kind_label?: string | null;
  /** 收入／支出／轉帳（後端算好的白話）。 */
  display_type: string;
  status: string;
  status_label: string;
  review_status: string;
  review_status_label?: string | null;
  summary: string;
  total: number;
  source_doc_no: string | null;
  warnings: AccWarning[];
}

export interface VoucherLineOut {
  seq: number;
  account: { id: string; code: string; name: string; explanation: string | null };
  debit: number;
  credit: number;
  party: { kind: string; id: string; name: string } | null;
  memo: string | null;
  invoice_no: string | null;
  due_date: string | null;
}

/** 互相連結的傳票（沖回、被沖回、更正）。 */
export interface VoucherRef {
  id: string;
  doc_no: string | null;
}

/** 傳票（`GET /api/v1/accounting/vouchers/{id}`）。 */
export interface VoucherOut extends VoucherListItem {
  lines: VoucherLineOut[];
  money_flow: { effect: string; because: string[] };
  /** `name` 是後端組好的顯示文字，系統製單時例如「系統（代表 王小明）」。 */
  prepared_by: { kind: string; name: string; on_behalf_of_name: string | null; original_actor_name: string | null };
  prepared_at?: string | null;
  posted_by_name: string | null;
  posted_at?: string | null;
  reviewed_by_name: string | null;
  reviewed_at?: string | null;
  reverses: VoucherRef | null;
  reversed_by: VoucherRef | null;
  correction_of: VoucherRef | null;
  adjusted: { at: string; by_name: string; reason: string } | null;
  source_link: { kind: string; id: string; doc_no: string | null } | null;
  row_version: number;
  /** 主要按鈕（例如草稿的「過帳」）；後端依權限決定，沒有就不顯示。 */
  next_action?: AccAction | null;
  /** 其他按鈕（作廢草稿、沖回、調整）；後端依權限決定。`update` 代表草稿可以修改（不顯示成按鈕）。 */
  secondary_actions?: AccAction[];
}

/** 入帳待處理的一列（`GET /api/v1/accounting/posting/pending`）。 */
export interface PostingPendingItem {
  event_id: number;
  seq: number;
  event_type: string;
  event_type_label?: string | null;
  doc_kind: string | null;
  doc_id: string | null;
  doc_no: string | null;
  occurred_on: string;
  code: string;
  message: string;
  attempts: number;
  age_days: number;
  actions: AccAction[];
}

/** 期初餘額的統制科目（應收、應付、存貨等），金額由系統決定。 */
export interface OpeningControl {
  role: string;
  label: string;
  /** 填「你帳上的數字」時送的科目（角色所在的科目，後端給）。 */
  account_id?: string;
  /** 角色的正常餘額方向：數字照這個方向轉成借或貸。 */
  normal_side?: "debit" | "credit";
  amount: number;
  user_amount: number | null;
  diff: number;
  message: string;
}

/** 可以新增期初未沖項目的角色（`GET /opening` 的 `open_item_roles`，後端依角色旗標決定）。 */
export interface OpeningItemRole {
  role: string;
  label: string;
  /** `receivable`（別人欠我們）或 `payable`（我們欠別人）。 */
  side: "receivable" | "payable";
  requires_party: boolean;
}

/** 期初未沖項目（`GET /opening/open-items`）。 */
export interface OpeningItemOut {
  id: string;
  side: "receivable" | "payable";
  role: string | null;
  role_label: string | null;
  party_kind: string | null;
  party_id: string | null;
  party_name: string | null;
  doc_no: string | null;
  doc_date: string;
  due_date: string | null;
  invoice_no: string | null;
  original_amount: number;
  amount: number;
  open_amount: number;
  /** 已經被收付款沖過（不能修改或移除）。 */
  matched?: boolean;
  /** `update_open_item`、`delete_open_item`（後端依狀態與權限給）。 */
  actions?: AccAction[];
}

export interface OpeningLineOut {
  account: { id: string; code: string; name: string; explanation?: string | null };
  debit: number;
  credit: number;
}

/** 期初餘額（`GET /api/v1/accounting/opening`）。 */
export interface OpeningStatusOut {
  state: "draft" | "posted" | "skipped";
  voucher_id: string | null;
  lines: OpeningLineOut[];
  control: OpeningControl[];
  debit_total: number;
  credit_total: number;
  row_version?: number | null;
  /** 開帳精靈的步驟（後端算好狀態與「去處理」連結）。 */
  steps?: WorkflowStep[];
  /** 目前狀態的白話說明（後端定義）。 */
  state_label?: string | null;
  /** 可以做的事（後端依權限給）：`save` 儲存草稿、`post` 過帳開帳傳票、`skip` 沒有期初餘額、`reverse` 沖回開帳傳票。 */
  actions?: AccAction[];
  /** 可以新增期初未沖項目的角色。 */
  open_item_roles?: OpeningItemRole[];
}

/* ── 會計 SP3 Task 11：收款、付款、費用、欠款、支票 ─────────────── */

/** 單據附加的原始憑證（照片、PDF）。 */
export interface AttachmentRef {
  id: string;
  file_name: string;
  mime: string;
}

/** 還沒沖完的應收或應付（`GET /api/v1/accounting/open-items`）。`open_amount` 與 `overdue` 由後端算好。 */
export interface OpenItemOut {
  id: string;
  doc_kind: string | null;
  doc_id: string | null;
  doc_no: string | null;
  doc_date: string;
  due_date: string | null;
  amount: number;
  open_amount: number;
  overdue: boolean;
}

/** 收款或付款要沖的一筆（送出與單據輸出共用）。 */
export interface AllocationIn {
  open_item_id: string;
  amount: number;
}

export interface AllocationOut extends AllocationIn {
  doc_no: string | null;
  doc_kind?: string | null;
  doc_id?: string | null;
}

/** 收款單、付款單（`/api/v1/accounting/receipts|payments/{id}`）。 */
export interface CashDocOut extends DocOut {
  party_kind: string | null;
  party_id: string | null;
  party_name: string | null;
  method: string;
  method_label: string;
  bank_account_id: string | null;
  bank_account_name?: string | null;
  check_no: string | null;
  check_due_date: string | null;
  amount: number;
  fee: number;
  allocations: AllocationOut[];
  /** 多收（多付）而記為預收（預付）的金額說明，後端組好。 */
  excess_label?: string | null;
  vouchers?: { id: string; doc_no: string | null }[];
  attachments?: AttachmentRef[];
}

/** 費用類別（`GET /api/v1/accounting/expense-categories`），最近用過的在前面。 */
export interface ExpenseCategory {
  account_id: string;
  label: string;
  explanation: string | null;
  recent: boolean;
  /** 選這個類別時的說明（例如製造費用：「這筆會在月底分攤到工單成本」）。 */
  hint?: string | null;
}

/** 費用單（`/api/v1/accounting/expenses/{id}`）。 */
export interface ExpenseOut extends DocOut {
  account_id: string;
  category_label: string;
  description: string;
  amount: number;
  evidence: string;
  invoice_format: string | null;
  invoice_format_label?: string | null;
  invoice_no: string | null;
  seller_tax_id: string | null;
  /** 發票日期（沒填時進項憑證用費用日期），`YYYY-MM-DD`。 */
  invoice_date?: string | null;
  /** 發票金額含稅（格式 22 的二聯式收銀機發票、交通票根，Ruling T19-m4）。 */
  amount_includes_tax?: boolean;
  /** 發票能不能扣抵（`/erp/options` 的 `deduction_codes` 的值）；收據時為 null。 */
  deduction_code?: string | null;
  deduction_label?: string | null;
  paid: string;
  pay_from: string | null;
  bank_account_id: string | null;
  supplier_id: string | null;
  /** 還沒付時付給的供應商名稱（修改表單顯示目前的選擇）。 */
  supplier_name?: string | null;
  /** 付款方式的白話（例如「從公司帳戶付」「還沒付，付給大同茶行」），後端組好。 */
  payment_label: string;
  hint: string | null;
  attachments: AttachmentRef[];
}

/** 帳齡的一列（`GET /api/v1/accounting/ar/aging`、`/ap/aging`）。 */
export interface AgingRow {
  party_kind: string;
  party_id: string;
  name: string;
  current: number;
  d1_30: number;
  d31_60: number;
  d61_90: number;
  d90_plus: number;
  total: number;
}

/** 帳齡欄位（分桶的鍵、欄名與是否逾期都由後端定義）。 */
export interface AgingColumn {
  key: "current" | "d1_30" | "d31_60" | "d61_90" | "d90_plus";
  label: string;
  overdue: boolean;
}

/** 欠款頁的頁籤（`GET /api/v1/accounting/balances/views`），後端依權限給。 */
export interface BalancesView {
  key: "ar" | "ap";
  label: string;
}

export interface AgingOut {
  columns: AgingColumn[];
  rows: AgingRow[];
  totals: Omit<AgingRow, "party_kind" | "party_id" | "name">;
  /** 頁面上的建立按鈕（例如「新增收款」），後端依權限給。 */
  create_actions?: AccAction[];
}

/** 對帳單（`GET /api/v1/accounting/ar/statement`、`/ap/statement`）。 */
export interface StatementOut {
  opening: number;
  rows: { date: string; doc_no: string; kind: string; amount: number; balance: number }[];
  closing: number;
}

/** 支票（`GET /api/v1/accounting/checks`）。 */
export interface CheckOut {
  id: string;
  direction: string;
  direction_label: string;
  check_no: string;
  due_date: string;
  amount: number;
  party_name: string | null;
  status: string;
  status_label: string;
  receipt_id: string | null;
  payment_id: string | null;
  row_version: number;
  /** 可以做的事（`clear` 兌現、`bounce` 退票），後端依狀態與權限給。 */
  actions: AccAction[];
}

/** 往來對象的餘額（`GET /api/v1/accounting/party-balance`），整數元。 */
export interface PartyBalance {
  receivable: number;
  payable: number;
  advance: number;
  prepaid: number;
  overdue: number;
}

/* ── 會計 SP3 Task 14：帳簿、報表、追查、老闆看板、月結 ─────────────── */

/** 帳簿、報表、追查清單的一欄：欄名、是否為金額（靠右、千分位）由後端給。 */
export interface ReportColumn {
  key: string;
  label: string;
  numeric: boolean;
  /** 這一欄的文字可以點到該列的傳票（例如傳票號碼）。 */
  link?: boolean;
}

/** 追查一個數字：組成它的科目與期間（`GET /reports/drill`）。 */
export interface ReportDrill {
  account_ids: string[];
  period_from: string;
  period_to: string;
  party_kind?: string | null;
  party_id?: string | null;
}

/** 報表的一列：第一欄文字是 `label`（欄位鍵 `label`）；`kind` 決定樣式（段落、明細、小計、合計）。 */
export interface ReportRow {
  key: string;
  label: string;
  level: number;
  kind: "section" | "line" | "subtotal" | "total";
  /** 欄位鍵 → 值：`numeric` 欄是整數元，其他欄是文字；沒有值是 null。 */
  cells: Record<string, number | string | null>;
  /**
   * 欄位鍵 → 組成這個數字的追查條件（可以多組，例如累積盈虧＝保留盈餘科目的全部期間加上以前年度的損益科目）；
   * 沒有的數字不能點。
   */
  drills?: Record<string, ReportDrill[]>;
}

/** 四張報表（試算表、損益表、資產負債表、權益變動表）共用的輸出。 */
export interface ReportOut {
  title: string;
  period_label: string;
  columns: ReportColumn[];
  rows: ReportRow[];
  /** 試算表：借貸合計是否相等（false 代表程式錯誤）。 */
  balanced?: boolean;
  /** 資產負債表：資產與負債加權益是否相等。 */
  check?: { assets: number; liabilities_equity: number; balanced: boolean } | null;
}

/** 帳簿或追查清單的一列：`voucher_id` 有值時可以點到傳票。 */
export interface LedgerTableRow {
  voucher_id: string | null;
  cells: Record<string, string | number | null>;
}

/** 日記簿、總分類帳、明細分類帳（`GET /books/journal|general|subsidiary`）。期初、期末也是後端給的列。 */
export interface BookOut {
  title: string;
  period_label: string;
  columns: ReportColumn[];
  rows: LedgerTableRow[];
}

/** 組成一個數字的傳票（`GET /reports/drill`）：`summary` 欄排第一欄。 */
export interface DrillOut {
  columns: ReportColumn[];
  rows: LedgerTableRow[];
}

/** 老闆看板（`GET /api/v1/accounting/dashboard`）：沒有權限看的數字不會出現。 */
export interface DashboardOut {
  revenue_month?: number;
  gross_margin?: { amount: number; final: boolean };
  cash_and_bank?: number;
  receivable?: { total: number; overdue: number };
  payable?: { total: number; due_30: number };
  /** 每個數字的白話一句（後端組好）。 */
  sentences: Record<string, string>;
  /** 每張卡片的標題（後端定義）。 */
  labels: Record<string, string>;
}

/** 月結步驟中可以點過去處理的原因。 */
export interface CloseReason {
  text: string;
  link?: string | null;
  /** 單據種類（例如業務草稿的 `pur_receipt`）：沒有 `link` 時連到該種單據的清單頁。 */
  kind?: string | null;
}

/** 月結步驟的「日後處理」勾選：`label` 是要勾選確認的事。 */
export interface CloseAck {
  label: string;
  acknowledged: boolean;
  /** 這個人現在能不能勾（後端依權限與狀態決定）。 */
  allowed: boolean;
}

/** 月份清單的一列（`GET /api/v1/accounting/closing`）。 */
export interface ClosingPeriodOut {
  period: string;
  period_label: string;
  status: string;
  status_label: string;
  locked_at: string | null;
  locked_by_label: string | null;
}

/** 一個月份的月結（`GET /api/v1/accounting/closing/{yyyymm}`）。 */
export interface MonthCloseOut {
  period: string;
  period_label: string;
  status: string;
  status_label: string;
  locked_at?: string | null;
  locked_by_label?: string | null;
  steps: WorkflowStep[];
  /** 必須完成的步驟都通過、需要勾選的也都勾了（後端算好）。 */
  ready: boolean;
  /** 可以按的按鈕（後端依狀態與權限給）：`lock` 結帳、`reopen` 重新開啟。 */
  actions: AccAction[];
}

/* ── 會計 SP3 Task 17：銀行對帳、撥款對帳 ─────────────── */

/** 銀行對帳單清單的一列（`GET /api/v1/accounting/bank-statements?bank_account_id=`）。 */
export interface BankStatementListItem {
  id: string;
  bank_account_id: string;
  bank_account_name: string;
  period_from: string;
  period_to: string;
  /** 整數元。 */
  opening_balance: number;
  closing_balance: number;
  line_count: number;
  /** 還沒對上（也沒忽略）的明細筆數。 */
  unmatched_count: number;
  imported_at: string | null;
}

/** 對帳單的表頭（`GET /bank-statements/{id}` 的 `statement`）。 */
export type BankStatementHead = BankStatementListItem;

/** 一筆比對建議：`label` 是確認後會做的事，`reason` 是為什麼這樣建議（後端組好）。 */
export interface BankSuggestion {
  id: string;
  kind: "receipt" | "payment" | "clear_payment" | "platform_payout";
  confidence: "exact" | "possible";
  /** 可信程度的白話（`possible` 是「可能是，請確認」）。 */
  confidence_label: string;
  label: string;
  reason: string;
  /** 前端是否預設勾選：同一份對帳單裡沒有更早的明細指到同樣的帳款或單據（沒給時視為 true）。 */
  preselected?: boolean;
}

/** 銀行明細（`GET /bank-statements/{id}` 的 `lines`）。顯示用的欄位值在 `cells`，欄名在 `columns`。 */
export interface BankLineOut {
  id: string;
  txn_date: string;
  /** 整數元：正數是存入，負數是支出。 */
  amount: number;
  balance: number | null;
  summary: string | null;
  memo: string | null;
  counterparty_account: string | null;
  status: string;
  status_label: string;
  suggestions: BankSuggestion[];
  /** 已對上的單據或傳票（`kind` 是單據種類，對 `DOC_PATHS`）。 */
  matched: { kind: string; id: string; doc_no: string | null } | null;
  note: string | null;
  /** 這筆明細可以怎麼處理（後端依狀態、金額方向與權限給）。 */
  actions: AccAction[];
  cells: Record<string, string | number | null>;
}

export interface BankStatementOut {
  statement: BankStatementHead;
  columns: ReportColumn[];
  lines: BankLineOut[];
  /** 整份對帳單的按鈕（例如還有沒對上的明細時的「重新比對」）；後端依權限給。 */
  actions?: AccAction[];
}

/** 銀行調節表的一列：照順序顯示；`kind` 決定樣式。 */
export interface ReconciliationRow {
  key: string;
  label: string;
  /** 整數元；段落標題沒有金額。 */
  amount: number | null;
  kind: "section" | "line" | "detail" | "total";
  date?: string | null;
  link?: string | null;
}

/** 銀行調節表（`GET /bank-accounts/{id}/reconciliation?period=YYYYMM`）：最後一列是差額。 */
export interface ReconciliationOut {
  period_label: string;
  rows: ReconciliationRow[];
  difference: number;
}

/** 撥款資料清單的一列（`GET /api/v1/accounting/payouts?channel_account_id=&status=`）。 */
export interface PayoutListItem {
  id: string;
  channel_account_id: string;
  channel_name: string;
  kind: string;
  kind_label: string;
  statement_key: string;
  period_from: string;
  period_to: string;
  payout_date: string | null;
  net_amount: number;
  status: string;
  status_label: string;
}

/** 撥款明細的一筆扣款或補貼：`raw_name` 是平台報表的原始欄位名稱。 */
export interface PayoutFeeOut {
  fee_kind: string;
  label: string;
  amount: number;
  raw_name: string | null;
  warnings: AccWarning[];
}

/** 撥款明細的一列：`match` 決定在哪個分頁；`explanation` 說明原因（後端組好）。 */
export interface PayoutLineOut {
  line_seq: number;
  channel_order_no: string | null;
  line_kind: string;
  gross: number;
  fees: PayoutFeeOut[];
  net: number;
  match: string;
  open_item_id: string | null;
  diff: number;
  explanation: string;
  /** 這一列確認時要選差額怎麼記（金額不同、找不到訂單）；不用選是空陣列。 */
  resolution_options: { value: string; label: string }[];
  cells: Record<string, string | number | null>;
}

/** 一份撥款資料（`GET /api/v1/accounting/payouts/{id}`）。 */
export interface PayoutOut {
  statement: PayoutListItem;
  /** 分頁（完全相符、金額不同、找不到訂單），名稱與筆數由後端給。 */
  tabs: { key: string; label: string; count: number }[];
  columns: ReportColumn[];
  lines: PayoutLineOut[];
  totals: { key: string; label: string; amount: number }[];
  /** 這個通路的待撥款：`explanation` 例如「這裡是錢包裡還沒提領的錢」。 */
  clearing: { label: string; balance: number; explanation: string } | null;
  superseded_by: { id: string } | null;
  warnings: AccWarning[];
  next_action: AccAction | null;
  secondary_actions: AccAction[];
}

/* ── 會計 SP3 Task 22：營業稅、進項發票、記帳士工作畫面、年結與封存 ─────────────── */

/** 表格（欄名與哪一欄是金額由後端給；每列的值在 `cells`）。 */
export interface AccTable {
  columns: ReportColumn[];
  rows: { key?: string; voucher_id?: string | null; cells: Record<string, string | number | null> }[];
}

/** 營業稅期清單的一列（`GET /api/v1/accounting/vat-periods`，陣列）。 */
export interface VatPeriodListItem {
  period: string;
  /** 例如「115 年 11–12 月」。 */
  period_label: string;
  status: string;
  status_label: string;
  due_date: string;
  days_left: number;
}

/** 帳與發票的一筆差異：`explanation` 是後端寫好的白話說明；`needs_review` 為 true 時畫面標「請確認」。 */
export interface VatDifference {
  kind: string;
  kind_label: string;
  amount: number;
  explanation: string;
  needs_review: boolean;
}

/** 營業稅期的下載檔（401 申報書檔、媒體檔、試算表 PDF、明細 Excel）。 */
export interface VatFile {
  key: string;
  label: string;
  url: string;
  file_name: string;
}

/** 一期營業稅（`GET /api/v1/accounting/vat-periods/{period}`）。 */
export interface VatPeriodOut extends VatPeriodListItem {
  steps: WorkflowStep[];
  /** 後端的提醒，`step` 是要顯示在哪一步（例如電子發票模組未啟用的說明在 `output`）。 */
  notices: { step: string; text: string }[];
  /** 各步驟的數字表格，鍵是步驟的 `key`。 */
  tables: Record<string, AccTable>;
  differences: VatDifference[];
  files: VatFile[];
  /** 第一期要由使用者填上期累積留抵。 */
  needs_carry_forward_in: boolean;
  /** 這一期目前用的上期累積留抵（第一期的表單以它為預設值）。 */
  carry_forward_in?: number | null;
  /** `prepare`、`mark_filed`、`reopen`（依狀態與權限給）。 */
  actions: AccAction[];
  result: { source_registered: boolean; mixed_exempt: boolean } | null;
}

/** 進項憑證清單（`GET /api/v1/accounting/input-docs?vat_period=`）。 */
/** 進項憑證連到的來源單據（一張發票可以對到好幾張進貨單）。 */
export interface InputDocSource {
  kind: string;
  id: string;
  doc_no: string | null;
  /** 白話的來源（例如「進貨單 PR-0001」），後端組好。 */
  label: string;
  net: number;
  tax: number;
}

export interface InputDocItem {
  id: string;
  status: string;
  status_label: string;
  row_version?: number;
  format_code?: string;
  /** 金額含稅（格式 22 的二聯式收銀機發票、交通票根）。 */
  amount_includes_tax?: boolean;
  /** 可以勾「金額含稅」時的勾選文字（後端給；不能勾的格式是 null）。 */
  tax_included_label?: string | null;
  /** `update`（修改）、`void`（作廢），依權限與狀態給。 */
  actions?: AccAction[];
  cells: Record<string, string | number | null>;
  sources?: InputDocSource[];
}

export interface InputDocsOut {
  columns: ReportColumn[];
  items: InputDocItem[];
  /** 已過帳但還沒有供應商發票號碼的進貨單；`reason` 是後端說明為什麼還沒有憑證。 */
  missing_receipts: { receipt_id: string; doc_no: string; supplier_name: string | null; total: number; reason?: string | null }[];
  /** 這些進貨單會影響什麼（後端給的說明，例如補上後才能扣抵）。 */
  missing_receipts_explanation?: string | null;
  /** `import`（匯入大平台進項發票，帶 `to`），依權限給。 */
  create_actions?: AccAction[];
}

/** 大平台進項發票核對結果的一列。 */
export interface InputImportRow {
  id: string;
  seller_tax_id: string;
  seller_name?: string | null;
  invoice_no: string;
  invoice_date: string;
  net: number;
  tax: number;
  status: string;
  status_label: string;
  explanation?: string | null;
  /** 可以連過去的進貨單（同賣方、還沒有進項憑證），由後端找好。 */
  receipt_candidates?: { id: string; label: string }[];
  actions: AccAction[];
}

/** 大平台進項發票核對結果（`GET /api/v1/accounting/vat/input-import?vat_period=`）。 */
export interface InputImportOut {
  sections: { key: string; label: string; explanation?: string | null; rows: InputImportRow[] }[];
}

/** 傳票確認的一張傳票。 */
export interface ReviewVoucher {
  voucher_id: string;
  doc_no: string | null;
  voucher_date?: string | null;
  summary: string;
  amount?: number | null;
  /** 有警示的傳票才有：為什麼要看一下。 */
  reasons?: AccWarning[];
  /** 每張的按鈕（`adjust` 帶 `to` 連到傳票、`question` 詢問客戶）。 */
  actions?: AccAction[];
}

/** 傳票確認的一組（依來源分組）。 */
export interface ReviewGroup {
  source_group: string;
  label: string;
  /** 沒有警示、可以整批確認的傳票。 */
  clean_ids: string[];
  items: ReviewVoucher[];
  warnings: ReviewVoucher[];
}

/** 傳票確認（`GET /api/v1/accounting/review?period=`）。 */
export interface ReviewOut {
  period: string;
  period_label: string;
  /** 可以選的期間（含決算調整期），名稱由後端給；沒給時畫面用月份選擇。 */
  periods?: { value: string; label: string }[];
  groups: ReviewGroup[];
  /** `review`（整批確認）；沒有權限時沒有。 */
  actions: AccAction[];
}

/** 記帳士的詢問（`GET /api/v1/accounting/questions?status=open`）。 */
export interface QuestionOut {
  id: string;
  text: string;
  asked_by_label?: string | null;
  created_at?: string | null;
  /** 問的是哪一張（站內連結）。 */
  link?: { label: string; to: string } | null;
  replies?: { text: string; by_label?: string | null; created_at?: string | null }[];
  /** `reply`（回覆記帳士）。 */
  actions: AccAction[];
}

/** 首頁的提醒（`GET /api/v1/accounting/reminders`），例如營業稅截止前 10 天。 */
export interface AccReminder {
  code: string;
  label: string;
  to?: string | null;
}

/** 保存年限（年度決算終了日加 5 年、10 年）。 */
export interface Retention {
  vouchers_until: string;
  books_until: string;
}

/** 會計年度清單的一列（`GET /api/v1/accounting/years`，陣列）。 */
export interface AccYearItem {
  fiscal_year: number;
  fiscal_year_label: string;
  status: string;
  status_label: string;
  closed_at: string | null;
  retention: Retention;
  archive_ready: boolean;
  /** 封存包的下載檔名（後端給，例如「04595257_2025_年度封存包.zip」）。 */
  archive_file_name: string;
}

/** 一個年度的年結（`GET /api/v1/accounting/years/{fy}`）。 */
export interface AccYearOut extends AccYearItem {
  steps: WorkflowStep[];
  /** 結帳分錄預覽。 */
  preview: AccTable;
  ready: boolean;
  /** `close`、`reopen`。 */
  actions: AccAction[];
}

/** 年度封存（`GET /api/v1/accounting/archives`）。 */
export interface ArchivesOut {
  items: AccYearItem[];
  /** `export_all`（匯出全部年度封存包）、`manual`（下載會計作業說明 PDF）。 */
  actions: AccAction[];
}

/** 定期傳票（`GET /api/v1/accounting/recurring`）。 */
export interface RecurringItem {
  id: string;
  name: string;
  summary: string;
  day_of_month: number;
  next_run_on: string | null;
  row_version: number;
  source_voucher?: { id: string; doc_no: string | null } | null;
  /** `update`、`archive`。 */
  actions: AccAction[];
  /** 例如 `recurring_failed`：「上次產生草稿失敗，…」（後端文字照顯示）。 */
  warnings?: AccWarning[];
}

export interface RecurringOut {
  items: RecurringItem[];
  create_actions: AccAction[];
}

/** 記帳士客戶清單上每家公司的待處理（`accounting.pending_summary`；公司沒有啟用會計時沒有）。 */
export interface ClientAccounting {
  pending_review: number;
  open_questions: number;
  posting_failed: number;
  bank_unmatched: number;
  last_locked: string | null;
  /** 最後結帳的期間名稱（後端給，例如「11 月」「2025 決算調整期」）；還沒有結帳的期間時是 null。 */
  last_locked_label: string | null;
  next_period: string;
  close_step: number;
  close_steps_total: number;
  vat: { period: string; period_label: string; status: string; status_label: string; due_date: string; days_left: number } | null;
  overdue_entries: number;
  /** 其他計數（`key` 是代碼，`label` 是後端給的名稱，例如「發票異常」）。 */
  extra: { key: string; label: string; count: number }[];
}

// --- 電子發票（SP4 Task 11）：發票清單、明細、需要處理與單據上的發票狀態 ---------------------

/** 發票的來源單據（手動開立是 null）；`doc_no` 是來源單號。 */
export interface EinvSource {
  kind: string;
  id: string;
  doc_no: string | null;
}

/** 發票清單的一列（`GET /api/v1/einvoice/invoices`）。 */
export interface EinvListItem {
  id: string;
  /** 還沒開出時是 null。 */
  number: string | null;
  issued_at: string | null;
  /** 「消費者」或買方名稱（後端組好）。 */
  buyer_label: string;
  total_amount: number;
  status: string;
  status_label: string;
  /** 仍然有效的折讓含稅合計（元）。 */
  allowance_total: number;
  source: EinvSource | null;
  /** 存證期限；已存證、作廢等不用盯的是 null。 */
  deadline_at: string | null;
  /** 模擬加值中心開的（不是真的發票）。 */
  simulated: boolean;
}

export interface EinvListPage {
  items: EinvListItem[];
  next_cursor: string | null;
}

export interface EinvError {
  code: string;
  message: string | null;
}

/** 作廢：`mode` 是 `void`（可以作廢）、`allowance`（改開全額折讓單）或 null（不行，看 `explanation`）。 */
export interface EinvVoidAction {
  allowed: boolean;
  mode: "void" | "allowance" | null;
  explanation: string | null;
}

export interface EinvActions {
  void: EinvVoidAction;
  cancel_reissue: { allowed: boolean; explanation: string | null };
  allowance: { allowed: boolean; remaining: number };
  retry: boolean;
  fix: boolean;
  issue_draft: boolean;
  refresh_draft: boolean;
  proof_pdf: boolean;
  /** 作廢或註銷的送出工作已停止重試：可以重新送出（`POST …/invoices/{id}/retry-void`）。 */
  retry_void?: boolean;
}

export interface EinvAllowance {
  id: string;
  allowance_number: string;
  provider_allowance_no: string | null;
  source_kind: string;
  issued_at: string | null;
  period: string | null;
  tax_type_label: string;
  amount: number;
  tax_amount: number;
  total: number;
  reason: string | null;
  status: string;
  status_label: string;
  last_error: EinvError | null;
  row_version: number;
  /** 系統依銷貨退回自動開立的折讓：作廢前要看到的提醒（作廢不會調整庫存與銷貨）；手動開的為 null。 */
  void_warning?: string | null;
  /** `retry_void`：折讓作廢的工作已停止重試（`POST …/allowances/{id}/retry-void`）。 */
  actions: { void: boolean; resolve_issue: boolean; resolve_void: boolean; retry_void?: boolean };
}

export interface EinvVoidRecord {
  id: string;
  kind: string;
  kind_label: string;
  /** 作廢的來源（例如銷貨退回自動作廢，SP4 Task 13）；手動作廢可能沒有。 */
  source?: string | null;
  source_label?: string | null;
  reason: string;
  status: string;
  status_label: string;
  done_at: string | null;
  last_error: EinvError | null;
}

export interface EinvLine {
  seq: number;
  description: string;
  qty: string;
  unit_price_minor: number;
  /** B2C 含稅、B2B 未稅（元）。 */
  amount: number;
  /** 課稅別代碼（後端定義）。 */
  tax_type: string;
  tax_type_label: string;
  remark: string | null;
}

/** 發票明細（`GET /api/v1/einvoice/invoices/{id}`）。 */
export interface EinvDetail extends EinvListItem {
  kind: string;
  period: string | null;
  random_number: string | null;
  buyer_tax_id: string | null;
  buyer_name: string | null;
  /** 載具只有遮罩後的號碼。 */
  carrier: { type_label: string; masked: string | null } | null;
  donate_npoban: string | null;
  print_mark: string | null;
  tax_type_label: string;
  remark: string | null;
  amounts: {
    sales_amount: number;
    zero_tax_sales_amount: number;
    free_tax_sales_amount: number;
    tax_amount: number;
    total_amount: number;
    net: number;
    tax: number;
  };
  lines: EinvLine[];
  allowances: EinvAllowance[];
  voids: EinvVoidRecord[];
  reissued_from: { id: string; number: string | null } | null;
  reissued_to: { id: string; number: string | null } | null;
  last_error: EinvError | null;
  row_version: number;
  actions: EinvActions;
  warnings: { code: string; label: string }[];
}

/** 需要處理的一筆（`GET /api/v1/einvoice/attention`，SP4 Task 13 的契約）。 */
export interface EinvAttentionItem {
  code: string;
  invoice_id: string | null;
  allowance_id: string | null;
  number: string | null;
  source_doc_no: string | null;
  /** 原因（一句白話）。 */
  title: string;
  /** 下一步怎麼做。 */
  next_step: string | null;
  deadline_at: string | null;
  /** 通路彙總發票的請求（`rebuild_draft` 用）。 */
  request_id?: number | null;
  actions?: Record<string, boolean>;
}

export interface EinvAttention {
  items: EinvAttentionItem[];
  count: number;
}

/** 單據上的發票狀態（`GET /api/v1/einvoice/by-source`）。 */
export interface EinvStatusView {
  invoice_id: string | null;
  number: string | null;
  status: string;
  status_label: string;
  issued_on: string | null;
}

/** 通路訂單的發票責任（`GET /api/v1/einvoice/responsibility`）。 */
export interface EinvResponsibility {
  responsibility: string;
  responsibility_label: string;
  /** 「由{平台}開立，不需要你開」；商家自己開時是 null。 */
  issuer_label: string | null;
}

/** 手機條碼、捐贈碼的驗證（`POST /api/v1/einvoice/verify`）：`valid` 為 null 表示加值中心暫時無法回答。 */
export interface EinvVerify {
  valid: boolean | null;
  message: string | null;
}

// --- 電子發票（SP4 Task 14）：設定精靈、字軌、通路發票模式、累積待送、外部發票與首頁卡片 ---------

/** 金鑰狀態：只有是否已設定、末四碼與更新時間（金鑰本身不會回到前端）。 */
export interface EinvCredentialStatus {
  configured: boolean;
  last4: string | null;
  updated_at: string | null;
}

/** 試開的測試發票（只寫在 `einvoice_trial`，不進發票清單與營業稅）。 */
export interface EinvTrialItem {
  id: string;
  kind: string;
  number: string | null;
  issued_at: string | null;
  status: string;
  status_label: string;
  actions: { void: boolean };
}

/** 啟用（或恢復）被擋下時缺的一項（409 `einvoice_not_ready` 的 `detail.missing`）：`step` 是精靈的步驟鍵。 */
export interface EinvMissing {
  key: string;
  step: string;
  label: string;
}

/**
 * 電子發票設定（`GET /api/v1/einvoice/settings`，SP4 Task 8）。只有 `einvoice:read` 的角色拿不到
 * 特店編號、金鑰狀態、負責人、電話與每張試開發票，所以這些欄位是選填。
 */
export interface EinvSettings {
  provider: string;
  status: string;
  status_label: string;
  actions: { activate: boolean; suspend: boolean; resume: boolean };
  seller_name: string | null;
  seller_address: string | null;
  person_in_charge?: string | null;
  phone?: string | null;
  default_carrier_policy: string | null;
  auto_issue: boolean;
  default_zero_tax_reason: string | null;
  default_customs_clearance_mark: string | null;
  wizard_acks: { apply_tracks: boolean; contract: boolean };
  merchant_id_test?: string | null;
  merchant_id_live?: string | null;
  credentials?: { test: EinvCredentialStatus; live: EinvCredentialStatus };
  test_ok_at: string | null;
  live_ok_at: string | null;
  activated_at: string | null;
  suspended_reason: string | null;
  trial: { b2c_issued: boolean; b2b_issued: boolean; b2c_voided?: boolean; b2b_voided?: boolean; all_voided: boolean; items?: EinvTrialItem[] };
  /** 精靈的步驟（依步驟順序），名稱是後端的 `label`。 */
  steps: { key: string; label: string; done: boolean }[];
  /** 連的是綠界測試替身（不是綠界本身）。 */
  stub: boolean;
  row_version: number;
}

/** 累積待送（`GET /api/v1/einvoice/backlog`）。 */
export interface EinvBacklog {
  pending_requests: { request_id: number; kind: string; kind_label: string; source_doc_no: string | null; total: number | null; occurred_at: string | null }[];
  held_invoices: { invoice_id: string; source_doc_no: string | null; total_amount: number; held_reason: string; held_reason_label: string; kind_label: string }[];
  pending_requests_next_cursor: string | null;
  held_invoices_next_cursor: string | null;
  store_sales: { store_sale_id: string; doc_no: string; business_date: string; invoice_count: number }[];
  /** `send_held`：送出累積的請求與暫停的發票；`register_store_sales`：補登門市銷售發票。 */
  actions: { send_held: boolean; register_store_sales: boolean };
}

/** 字軌的一段（`GET /api/v1/einvoice/tracks`）。 */
export interface EinvTrack {
  period: string;
  period_label: string;
  track: string;
  start_no: number;
  end_no: number;
  status: string | null;
  status_label: string | null;
  usable: boolean;
  used_count: number;
  remaining: number;
  low: boolean;
  estimated_run_out: string | null;
  enough_for_period: boolean;
  run_out_label: string | null;
}

export interface EinvWarning {
  code: string;
  label: string;
  [k: string]: unknown;
}

export interface EinvTracks {
  items: EinvTrack[];
  synced_at: string | null;
  warnings: EinvWarning[];
  actions: { sync: boolean; add: boolean };
}

/** 一個通路帳號的發票模式（`GET /api/v1/einvoice/channel-modes`）。 */
export interface EinvChannelMode {
  channel_account_id: string;
  name: string;
  kind: string;
  kind_label: string;
  mode: string;
  mode_label: string;
  responsibility: string;
  responsibility_label: string;
  issuer_label: string | null;
  upcoming: { mode: string; mode_label: string; effective_from: string } | null;
  options: { mode: string; label: string }[];
  history: { mode: string; mode_label: string; effective_from: string; pending: boolean; set_by_name: string | null }[];
  actions: { update: boolean };
}

/** 平台開立提醒（`GET /api/v1/einvoice/platform-reminders`）：`text` 是後端寫好的一句話。 */
export interface EinvReminder {
  id: string;
  label: string;
  /** 整數元。 */
  amount: number;
  status: string;
  request_id: number | null;
  source_doc_no: string | null;
  text: string;
}

/** 首頁卡片（`GET /api/v1/einvoice/summary`，SP4 Task 13 的契約）。 */
export interface EinvSummary {
  status: string;
  status_label: string;
  /** 卡片標題（例如「發票異常 2 張」「沒有發票異常」「電子發票尚未開通」）。 */
  headline: string;
  attention_count: number;
  held_count: number;
  current_period: string;
  current_period_label: string;
}

/** 開發者頁的選項（`GET /api/v1/developer/options`，SP5 R-25）：名稱與預設勾選都來自後端。 */
export interface DevScopeOption {
  value: string;
  label: string;
  default: boolean;
}
export interface DevOptions {
  scopes: DevScopeOption[];
  webhook_events: { value: string; label: string }[];
  /** 建立金鑰時可以綁定的自家官網通路帳號（SP5 Task 5；沙盒是空清單）。 */
  channel_accounts: { id: string; display_name: string }[];
  /** 輪換密鑰前的說明（後端依重疊期產生）。 */
  rotation_note: string;
}

/** 官網連線摘要（`GET /api/v1/developer/summary`，SP5 Task 5）。 */
export interface DevSummary {
  orders_24h: number;
  failures_24h: number;
  last_order_at: string | null;
  endpoints_active: number;
  worker_ok: boolean;
}

/** API 金鑰清單的一列（`GET /api/v1/developer/keys`）：只有前綴與末四碼，沒有原文。 */
export interface DevApiKey {
  id: string;
  name: string;
  /** `erp_live_<public_id>`（沙盒是 `erp_test_<public_id>`）。 */
  prefix: string;
  last4: string;
  scopes: string[];
  ip_allowlist: string[];
  return_url_hosts: string[];
  channel_account_id: string | null;
  expires_at: string | null;
  last_used_at: string | null;
  revoked_at: string | null;
}

/** webhook 端點（`GET /api/v1/developer/webhooks`）；`disabled_reason` 是後端寫好的白話（例如「連續 3 天送不到」）。 */
export interface DevWebhook {
  id: string;
  url: string;
  events: string[];
  status: string;
  status_label: string;
  disabled_reason: string | null;
  consecutive_failure_since: string | null;
  /** 輪換後舊密鑰到這個時間為止仍有效；沒有重疊期時為 null。 */
  previous_expires_at: string | null;
  created_at?: string;
  /** 這個端點目前可以按的動作（後端依狀態計算）。 */
  actions: { test: boolean; rotate_secret: boolean; disable: boolean; enable: boolean };
}

/** 一筆 webhook 投遞（`GET /api/v1/developer/deliveries`）；`last_response_excerpt` 已遮蔽、最多 512 字元。 */
export interface DevDelivery {
  id: string | number;
  event_id: string;
  event_type: string;
  attempt: number;
  status: string;
  status_label: string;
  last_status_code: number | null;
  last_error: string | null;
  last_response_excerpt: string | null;
  next_attempt_at: string | null;
  delivered_at: string | null;
  created_at: string;
  /** 能不能手動重送（後端與重送命令同一個規則：送不到、或等待超過 1 小時還沒送出）。 */
  can_redeliver: boolean;
}

export interface DevDeliveryPage {
  items: DevDelivery[];
  next_cursor: string | null;
}

/** 開放 API 的錯誤代碼（`GET /api/open/v1/errors`，SP5 R-25／Task 8）。 */
export interface OpenErrorCode {
  code: string;
  status: number;
  title: string;
  fix: string;
}

// ---- SP5 通路（Task 3、6、7、9 的契約；名稱一律是後端的 `*_label`） ----

/** 報表種類（`file_kinds[]`）：`label` 是後端的報表名稱。 */
export interface ChnFileKind {
  kind: string;
  label: string;
}

/** 通路頁的一個通路帳號（`GET /api/v1/channels/accounts`）。 */
export interface ChnAccount {
  channel_account_id: string;
  kind: string;
  /** 子專案 2 的通路種類名稱（R-9）。 */
  kind_label: string;
  /** 句子裡的平台名稱（例如「蝦皮」）。 */
  platform_name: string;
  display_name: string;
  external_shop_id: string | null;
  /** `file`（上傳報表）或 `api`（API 自動抓單）。 */
  connection: string;
  /** 連線方式的白話名稱（後端，Task 11）。 */
  connection_label: string;
  /** `active`、`paused` 或 `disconnected`。 */
  status: string;
  /** 連線狀態的白話（後端，Task 17）：中斷時說明要怎麼恢復，有訂單寫不進去時一併說明。 */
  status_label: string;
  /** 卡片要特別提醒的狀態句（暫停、中斷、有訂單寫不進去）；一切正常時 null。 */
  status_notice: string | null;
  /** 抓單或推播寫不進去的訂單（後端，Task 17）；沒有時 null。 */
  ingest_failures?: { count: number; last_external_order_id: string | null; last_code: string | null } | null;
  capabilities: string[];
  file_kinds: ChnFileKind[];
  /** 平台 API 憑證只回有沒有設定與末四碼；這個平台不需要憑證時為 null。 */
  credential: { configured: boolean; last4: string | null } | null;
  /** 要設定的平台 API 憑證欄位；這個平台不需要憑證時為 null。 */
  credential_fields: { key: string; label: string }[] | null;
  /** 目前角色在這個帳號可以按的動作（後端依權限與連線狀態計算）。 */
  actions: { pause: boolean; resume: boolean; set_credentials: boolean };
  last_synced_at: string | null;
  last_import_at: string | null;
  attention_count: number;
  /** 連線附表的版本（還沒有附表時是 0），`PATCH …/connection` 的 `If-Match-Record`。 */
  row_version: number;
}

/** 平台（`GET /api/v1/channels/platforms`，R-25）。 */
export interface ChnPlatform {
  kind: string;
  kind_label: string;
  platform_name: string;
  capabilities: string[];
  /** 這個平台可以選的連線方式（依轉接器能力，名稱是後端的，Task 11）。 */
  connections: { value: string; label: string }[];
  /** 建立通路帳號時賣場編號是否必填（子專案 2 的規則，Task 11）。 */
  shop_id_required: boolean;
  file_kinds: ChnFileKind[];
  credential_fields: { key: string; label: string }[] | null;
}

/** 部署環境（`GET /api/v1/channels/environment`）。 */
export interface ChnEnvironment {
  egress_ip: string | null;
  callback_base_url: string | null;
  push_reachable: boolean;
  /** 任一個替身旗標是 true（只反映設定；正式上線不應設定替身變數）。 */
  stubs?: boolean;
  /** 綠界物流連的是替身（設了 `INTEGRATIONS__ECPAY_LOGISTICS_BASE_URL_OVERRIDE`）。 */
  logistics_stub?: boolean;
  /** webhook 可以送到官網替身（設了 `INTEGRATIONS__WEBHOOK_STUB_HOST`）。 */
  webhook_stub?: boolean;
}

/** 待處理的三段說明（後端 `channels.attention.explain`）。 */
export interface ChnAttentionText {
  problem: string;
  reason: string;
  fix: string;
}

/** 平台訂單清單的一列（`GET /api/v1/channels/orders`）。 */
export interface ChnOrder {
  id: string;
  channel_account_id: string;
  account_label: string | null;
  external_order_id: string;
  status: string;
  status_label: string;
  placed_at: string | null;
  /** 整數元。 */
  order_total: number | null;
  attention: string | null;
  attention_text: ChnAttentionText | null;
  sales_order: { id: string; doc_no: string | null } | null;
  updated_at: string;
  /** 訂單的版本（`If-Match-Record`，Task 11）。 */
  row_version: number;
  /** 這項待處理可以按的動作（`rematch`／`resolve`，名稱是後端的；沒有待處理時是空的）。 */
  attention_actions: { code: string; label: string }[];
  /** 待處理旁邊要顯示的輔助工具（`item_search`：用品名找本系統商品）。 */
  attention_helpers: string[];
}

export interface ChnOrderPage {
  items: ChnOrder[];
  next_cursor: string | null;
}

/** 統一訂單（已依權限遮蔽個資；只列畫面用到的欄位）。 */
export interface ChnUnified {
  buyer?: { name?: string | null; phone?: string | null; email?: string | null; account_name?: string | null };
  recipient?: { name?: string | null; phone?: string | null; address?: string | null; cvs?: { brand?: string; store_id?: string; store_name?: string | null } | null };
  lines?: { external_line_id: string; seller_sku?: string | null; name: string; quantity: string | number; unit_price_cents: number; line_discount?: number }[];
  amounts?: { items_total?: number; seller_discount?: number; platform_discount?: number; shipping_fee_buyer?: number; order_total?: number };
  note?: string | null;
}

/** 訂單時間軸的一筆：`at` 是 ISO 時間，出貨與發票只有日期（`YYYY-MM-DD`）。 */
export interface ChnTimelineEntry {
  at: string;
  kind: string;
  text: string;
}

/** 平台訂單詳情（`GET /api/v1/channels/orders/{id}`）。 */
export interface ChnOrderDetail extends ChnOrder {
  status_raw: string | null;
  attention_params: Record<string, unknown>;
  /** 被目前的待處理蓋住、之後還會再提醒的發票資訊問題（後端的三段說明）；沒有時 null。 */
  covered_hint: ChnAttentionText | null;
  unified: ChnUnified;
  timeline: ChnTimelineEntry[];
}

/** 上傳平台報表的回應（`POST /api/v1/channels/imports`）。 */
export interface ChnUploadResult extends MutationResult {
  batch_id?: string;
  import_kind?: string;
  label?: string;
  channel_account_id?: string;
}

/** 預檢摘要（`GET /api/v1/channels/imports/{batch_id}/summary`）。 */
export interface ChnImportSummary {
  batch_id: string;
  import_kind: string;
  status: string;
  label: string;
  channel_account: { id: string; display_name: string };
  headline: string;
  sentence: string;
  orders: { total: number; new: number; existing: number; status_update: number; older_skipped: number; attention: number; skipped: number };
  unparsable_rows: number;
  /** `level`：`warning` 會匯入但進待處理；`error` 這張訂單不能匯入，要修正檔案或略過（Task 11）。 */
  attention_items: { row_no: number; external_order_id: string | null; level: string; code: string; text: ChnAttentionText }[];
  previous_upload: { at: string; by_name: string | null } | null;
  progress: { status: string; total: number; done: number; failed: number } | null;
}

// ---- SP5 物流（Task 11、15 的契約；名稱一律是後端的 `*_label`，狀態句是後端的 `label`） ----

/** 物流帳號（`GET /api/v1/logistics/accounts`）。憑證只回有沒有設定與末四碼。 */
export interface LogAccount {
  id: string;
  provider: string;
  provider_label: string;
  display_name: string;
  merchant_ref: string | null;
  environment: string;
  environment_label: string;
  connection: string;
  connection_label: string;
  status: string;
  status_label: string;
  services: { value: string; label: string }[];
  b2c_verified: boolean;
  capabilities: string[];
  credential: { configured: boolean; last4: string | null } | null;
  /** 要設定的 API 憑證（`hint` 是去哪裡找）；沒有 API 的物流服務是空的。 */
  credential_fields: { name: string; label: string; hint: string | null }[];
  /** 目前角色在這個帳號可以按的動作（後端依權限與帳號狀態計算）。 */
  actions: { pause: boolean; resume: boolean; set_credentials: boolean };
  updated_at: string;
  row_version: number;
  /** 貨態通知送得到這台主機（Task 15）。 */
  push_reachable: boolean;
  /** 改由排程查詢貨態時的說明句（後端依查詢間隔產生）；其他情況 null。 */
  poll_note: string | null;
}

/**
 * 物流業者（`GET /api/v1/logistics/carriers`）。`tracking_url` 是官方貨態查詢頁（沒有時 null）；
 * `attachable`：可以手動帶回單號（刷單號）；`tracking_file`：可以用託運單號檔案帶回。
 */
export interface LogCarrier {
  carrier: string;
  label: string;
  tracking_url: string | null;
  attachable: boolean;
  tracking_file: boolean;
}

/** 可以設定的物流服務（`GET /api/v1/logistics/providers`）：選項、名稱與憑證欄位都來自後端轉接器。 */
export interface LogProvider {
  provider: string;
  label: string;
  capabilities: string[];
  /** `needs_sender_cell`：以 API 建單時要填寄件人手機；`needs_b2c_verification`：要確認完成 B2C 測標。 */
  services: { value: string; label: string; needs_sender_cell: boolean; needs_b2c_verification: boolean }[];
  /** 環境選項（名稱與說明是後端的）。 */
  environments: { value: string; label: string; hint: string | null }[];
  connections: { value: string; label: string }[];
  /** 要設定的 API 憑證（`hint` 是去哪裡找）；沒有 API 的物流服務是空的。 */
  credential_fields: { name: string; label: string; hint: string | null }[];
  /** 可以建立物流帳號（平台物流、自行輸入單號是 false）。 */
  account_creatable: boolean;
}

/** 超商門市（品牌是物流業者代碼，名稱以 `carriers` 的 `label` 顯示）。 */
export interface LogCvsStore {
  brand: string | null;
  store_id: string | null;
  store_name: string | null;
}

/** 待出貨的平台訂單（`GET /api/v1/logistics/to-ship?group=`）。收件人姓名已依權限遮蔽。 */
export interface LogToShip {
  channel_order_id: string;
  external_order_id: string;
  account_label: string | null;
  group: string;
  recipient_name: string | null;
  cvs_store: LogCvsStore | null;
  cod_amount: number | null;
  sales_order: { id: string; doc_no: string | null };
}

/** 託運單（`GET /api/v1/logistics/consignments`）。`label` 是後端的一句話（`consignment_label`）。 */
export interface LogConsignment {
  id: string;
  channel_order_id: string | null;
  external_order_id: string | null;
  sales_order: { id: string; doc_no: string | null } | null;
  shipment_id: string | null;
  provider: string;
  provider_label: string;
  carrier: string;
  carrier_label: string;
  service: string;
  service_label: string;
  tracking_number: string | null;
  cvs_payment_no: string | null;
  cvs_store: LogCvsStore | null;
  cod_amount: number | null;
  status: string;
  status_label: string;
  label: string;
  tracking_url: string | null;
  created_at: string;
  closed_at: string | null;
  /** 建立或處理時的白話錯誤（已遮蔽）；沒有時 null。 */
  last_error: string | null;
  label_printed_at: string | null;
  can_void: boolean;
  void_hint: string | null;
  /** 還在建立中（綠界建單還沒有結果）。 */
  creating: boolean;
  /** 可以列印標籤。 */
  can_print: boolean;
  row_version: number;
}

export interface LogConsignmentPage {
  items: LogConsignment[];
  next_cursor: string | null;
}

/** 建立超商寄件單的回應（Task 15 `consignment.create_batch`）。 */
export interface LogBatchResult extends MutationResult {
  consignment_ids: string[];
}

// ---- SP5 撥款報表上傳（Task 14 的契約） ----

/** 上傳撥款報表的回應（`POST /api/v1/settlement-inbox/imports`）。 */
export interface SettlementUploadResult extends MutationResult {
  batch_id?: string;
  import_kind?: string;
  label?: string;
  channel_account_id?: string;
}

/** 一份撥款資料的預檢（`statements[]`）。 */
export interface SettlementStatement {
  statement_key: string;
  key_from_file: boolean;
  key_note: string | null;
  kind: string;
  kind_label: string;
  payout_date: string | null;
  period_from: string;
  period_to: string;
  lines: number;
  net_amount: number;
  mismatched_lines: number[];
  /** 確認前是子專案 3 的預檢狀態；它拒絕這份資料（看 `problem`）或已確認時是 null。 */
  status: string | null;
  status_label: string | null;
  problem: { code: string; message: string } | null;
  warnings: { code: string; label: string }[];
}

/** 確認後的結果（`results[]`）。 */
export interface SettlementResult {
  statement_key: string;
  kind: string;
  kind_label: string;
  status: string;
  status_label: string;
  statement_id: string | null;
  mismatched_lines: number[];
}

/** 撥款報表的預檢摘要（`GET /api/v1/settlement-inbox/imports/{batch_id}/summary`）。 */
export interface SettlementSummary {
  batch_id: string;
  import_kind: string;
  status: string;
  label: string;
  channel_account: { id: string; display_name: string };
  headline: string;
  details_purged: boolean;
  /** 明細已清除時的說明句（後端）；沒有清除時 null。 */
  details_purged_note: string | null;
  statements: SettlementStatement[];
  other_fee_columns: string[];
  notices: string[];
  unparsable_rows: number;
  previous_upload: { at: string; by_name: string | null } | null;
  results: SettlementResult[];
}

/* ── 從舊系統搬資料（SP6 Task 7；後端 `modules/migration/router.py`） ─────────────── */

/** 搬遷步驟的狀態：`locked` 是這一步要的模組沒有啟用。 */
export type MigrationStepStatus = "todo" | "done" | "skipped" | "locked";

/** 一個搬遷步驟還沒過期的匯入批次（`voided`：期初資料已作廢重匯）。 */
export interface MigrationBatch {
  id: string;
  status: "needs_mapping" | "checked" | "committing" | "committed" | "failed" | string;
  /** 狀態的白話名稱（後端；作廢的批次是「已作廢」）。 */
  status_label?: string;
  rows: number;
  committed_at: string | null;
  voided: boolean;
}

export interface MigrationStep {
  /** 搬遷種類（例如 `migration.item`）；最後兩步是 `reconcile`、`complete`。 */
  key: string;
  label: string;
  /** 精靈順序（"2"、"2a"…；同一個數字是同一步，字母是附屬的種類）。 */
  order: string;
  status: MigrationStepStatus;
  /** 狀態的白話名稱（後端）。 */
  status_label?: string;
  batches: MigrationBatch[];
  skipped: boolean;
  /** 這一步要啟用的模組與它的名稱（沒有限制時 null）。 */
  requires_module?: string | null;
  requires_module_label?: string | null;
  /** 目前的人能不能做這一步（角色權限）；不能時 `reason` 說明要找誰。 */
  writable?: boolean;
  reason?: string | null;
  /**
   * 鎖住（`status === "locked"`）時的說明與連結（後端，例如「要先啟用會計模組」與
   * `{label: "前往啟用模組", to: "/company"}`）。沒給時前端沿用「〈模組名稱〉模組完成後開放」。
   */
  locked_reason?: string | null;
  locked_link?: { label: string; to: string } | null;
}

/** `GET /api/v1/migration/status` */
export interface MigrationStatus {
  opening_date: string;
  opening_date_locked: boolean;
  /** 目前的人不能改開帳日時的說明（已有過帳單據、已完成開帳或角色沒有權限）；可以改時 null。 */
  opening_date_reason?: string | null;
  opening_status: "not_started" | "in_progress" | "completed" | string;
  completed_at: string | null;
  accounting_enabled: boolean;
  steps: MigrationStep[];
  /** 開帳日設定的紀錄版本（設定開帳日的 If-Match-Record）。 */
  row_version: number;
  /** 開帳狀態的版本（完成與重新開帳的 If-Match-Record）。 */
  opening_version: number;
}

/** `GET /api/v1/migration/reconciliation`：金額是整數元，只有 `value_total_minor` 是分。 */
export interface MigrationReconciliation {
  controls: { role: string; label: string; detail_total: number; ledger_amount: number; diff: number; ok: boolean }[];
  debit_total: number;
  credit_total: number;
  balanced: boolean;
  suspense_amount: number;
  stock_summary: { warehouse_code: string; item_count: number; qty_total: string; value_total_minor: number }[];
  ar_aging: { bucket: string; label: string; amount: number }[];
  ap_aging: { bucket: string; label: string; amount: number }[];
  trial_balance_ok: boolean;
  blockers: string[];
  warnings: string[];
}

// ── SP6 Task 13：上限與唯讀、方案與帳單、匯出包、支援授權 ──

/** 用量提醒（`/api/v1/limits` 的 `warnings`，筆數達上限 80% 以上的集合；`label` 由後端給）。 */
export interface LimitsWarning {
  collection: string;
  label: string;
  count: number;
  limit: number;
}

/** `GET /api/v1/limits`：公司目前的限制；`message` 是後端的白話說明（null 時不顯示）。 */
export interface LimitsView {
  write_allowed: boolean;
  read_only_reason: string | null;
  message: string | null;
  days_left: number | null;
  plan_name: string | null;
  warnings: LimitsWarning[];
  seats: { used: number; limit: number | null };
}

export interface LabelOption {
  value: string;
  label: string;
}

/** 方案（`plans.plan_out`）；價格為整數元，`module_labels` 與 `modules` 同順序。 */
export interface BillingPlan {
  code: string;
  name: string;
  monthly_price: number;
  yearly_price: number;
  extra_seat_monthly_price: number;
  extra_seat_yearly_price: number;
  seats: number | null;
  record_limit: number | null;
  rate_limit_per_minute: number;
  modules: string[];
  module_labels?: string[];
  api_keys: number | null;
}

/** 目前的訂閱（`subscription.subscription_out`）；`status_label`、`cycle_label` 由後端給。 */
export interface BillingSubscription {
  plan_code: string;
  cycle: string;
  cycle_label?: string;
  extra_seats: number;
  status: string;
  status_label?: string;
  read_only_reason: string | null;
  trial_ends_at: string | null;
  current_period_start: string | null;
  current_period_end: string | null;
  grace_ends_at: string | null;
  cancel_requested_at: string | null;
  read_only_until: string | null;
  purge_after: string | null;
  pending_plan_code: string | null;
  pending_cycle: string | null;
  pending_extra_seats: number | null;
  row_version: number;
  /** 能不能停止訂閱、恢復訂閱（後端依訂閱狀態判斷）。 */
  can_cancel?: boolean;
  can_resume?: boolean;
  /** 到期日（`value` 是 ISO 時刻）與名稱（例如「試用到」「資料保留到」）；沒有日期時 null。 */
  until?: { label: string; value: string } | null;
}

export interface UsageRow {
  collection: string;
  label: string;
  count: number;
  limit: number | null;
}

/** `GET /api/v1/billing`。 */
export interface BillingView {
  subscription: BillingSubscription | null;
  plan: BillingPlan | null;
  plans: BillingPlan[];
  usage: UsageRow[];
  seats: { used: number; limit: number | null };
  cycles?: LabelOption[];
  cancel_explain?: string;
}

/** `GET /api/v1/billing/bills` 的一筆；`total` 為整數元。 */
export interface BillingBill {
  id: string;
  period_start: string;
  period_end: string;
  plan_name: string | null;
  total: number;
  status: string;
  status_label?: string;
  due_date: string;
  einvoice_no: string | null;
  paid_at: string | null;
}

/** `GET /api/v1/company/exports` 的一筆。 */
export interface CompanyExport {
  id: string;
  status: string;
  status_label?: string;
  created_at: string;
  expires_at: string | null;
  size_bytes: number | null;
  error_code: string | null;
}

/** `GET /api/v1/company/exports`：說明（內容與下載期限，後端給）與匯出包，新的在前。 */
export interface CompanyExportsView {
  explain: string;
  items: CompanyExport[];
}

export interface SupportHoursOption {
  value: number;
  label: string;
  explain: string;
}

export interface SupportGrant {
  id: number;
  hours: number;
  operator_name: string | null;
  starts_at: string;
  expires_at: string;
  status: string;
  status_label: string;
}

/** `GET /api/v1/company/support-grants`（R-29：說明與時長選項由後端給）。 */
export interface SupportGrantsView {
  explain: string;
  hours_options: SupportHoursOption[];
  grants: SupportGrant[];
}

/** `GET /api/v1/support/session`：平台支援人員目前的身分（支援模式以它取代 `/auth/me`）。 */
export interface SupportSessionInfo {
  grant_id: number;
  company_id: string;
  company_name: string;
  operator_name: string;
  expires_at: string;
  role: string;
  role_label: string;
  permissions: string[];
}

/** `POST /api/v1/support/session/start` 的回應。 */
export interface SupportSessionStarted {
  grant_id: number;
  company_id: string;
  company_name: string;
  expires_at: string;
}

// --- SP6 Task 22：系統授權與診斷包、個資請求、遮罩顯示 ---------------------------------------------

/** `GET /api/v1/license`（自架版）：授權狀態；文字（`message`、`footer`、`state_label`）照登後端。 */
export interface LicenseView {
  state: string;
  state_label: string;
  licensee_name: string | null;
  licensee_tax_id: string | null;
  plan: string | null;
  expires_at: string | null;
  updates_until: string | null;
  days_left: number | null;
  clock_skew: boolean;
  message: string;
  /** 每個畫面頁尾的「授權給：…」；沒有可用的授權時是 null。 */
  footer: string | null;
  /** 目前的人看得到到期前的剩餘天數提示（老闆與會計，後端決定）。 */
  remind?: boolean;
}

/** `GET /api/v1/ops/diagnostics/preview`：診斷包裡每個檔案與內容摘要。 */
export interface DiagnosticsPreview {
  explain: string;
  files: { name: string; summary: string }[];
}

/** 個資請求的選項（`GET /api/v1/privacy/options`，R-29：查找方式與請求種類由後端給）。 */
export interface PrivacyOptions {
  key_kinds: LabelOption[];
  request_kinds: LabelOption[];
  close_statuses: LabelOption[];
  due_days: number;
  explain: string;
  stop_use_explain: string;
  /** 匯出給當事人之後的說明（含下載代碼的期限，後端給）。 */
  export_note?: string;
}

/** `GET /api/v1/privacy/requests` 的一筆；`days_left` 結案後是 null，逾期為負數。 */
export interface PrivacyRequest {
  id: number;
  kind: string;
  kind_label: string;
  received_on: string;
  due_on: string;
  days_left: number | null;
  status: string;
  status_label: string;
  result_note: string | null;
  row_version: number;
}

export interface PrivacyRequestsView {
  explain: string;
  items: PrivacyRequest[];
}

/** 查找到的一筆資料（`display` 含個資，只放在元件的區域狀態）。 */
export interface PrivacyHit {
  source: string;
  label: string;
  target_table: string;
  target_id: string;
  display: string;
  record_class: string;
  doc_date: string | null;
  /** 「更正」連到原紀錄的頁面路徑；沒有可以修改的頁面時是 null。 */
  link: string | null;
}

export interface PrivacyRetained {
  hit: PrivacyHit;
  clear_after: string;
  retained_until: string;
  /** 「依法保留至 2036/12/31」（後端的句子）。 */
  retained_label: string;
}

/** `POST /api/v1/privacy/lookup` 的回應。 */
export interface PrivacyLookup {
  hits: PrivacyHit[];
  plan: { erase: PrivacyHit[]; restrict: PrivacyRetained[]; summary: string };
}

// ── SP6 Task 23：條款與同意、我的邀請、統一編號申請 ──

/**
 * 條款文件的摘要（`GET /api/v1/legal`、409 的 `detail.documents` 與待同意清單共用）；`label` 是後端的白話名稱，
 * `scope` 說明在哪裡同意（`account`：註冊；`company`：建立公司），`request_field` 是同意時請求要帶的欄位
 * （`accept`：註冊的 `{種類: 版本}`；`accept_dpa`：建立公司的版本）。
 */
export interface LegalDocBrief {
  kind: string;
  label: string;
  version: number;
  effective_at: string;
  scope: "account" | "company";
  request_field: string;
}

export type LegalDocSummary = LegalDocBrief;

/** `GET /api/v1/legal/{kind}`：目前生效的版本，內容是 Markdown。 */
export interface LegalDocument extends LegalDocBrief {
  content_md: string;
}

/** `pending_legal` 的一筆：重大變更的差異摘要；個資委託處理條款另帶代表同意的公司。 */
export interface PendingLegal extends LegalDocBrief {
  summary: string | null;
  company_id?: string;
  company_name?: string;
}

/** 雲端正式模式的登入與 `/auth/me` 另帶待同意的條款（自架版沒有這個欄位）。 */
export interface SessionPayload {
  pending_legal?: PendingLegal[];
}

/** 寫入的回應：邀請信因收件人這一小時的額度延後寄出時為 true（重送時沒有）。 */
export interface MutationResult {
  mail_deferred?: boolean;
}

/** `GET /api/v1/auth/invitations` 的一筆：寄給目前帳號、尚未接受的邀請。 */
export interface InboxInvitation {
  kind: string;
  id: string;
  inviter_name: string | null;
  company_or_firm_name: string;
  roles: string[];
  role_labels: string[];
  expires_at: string;
}

/** `POST /api/v1/company/tax-id-claims` 的回應（202）：`message` 照登。 */
export interface TaxIdClaimReceived {
  id: number;
  status: string;
  message: string;
}
