<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { ApiError, get } from "../../../api/client";
import type { DocOut, EditableLine, LineColumn } from "../../../api/types";
import { formatCents, formatTwd } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../PageHead.vue";
import DocList from "./DocList.vue";
import DocPage from "./DocPage.vue";
import ItemPicker from "./ItemPicker.vue";
import ListExportButton from "./ListExportButton.vue";
import LineEditor from "./LineEditor.vue";
import PartyPicker from "./PartyPicker.vue";
import VoidPanel from "./VoidPanel.vue";
import { UNSUPPORTED_HINT, type ConvertSpec, type DocConfig, type FieldContext, type HeaderField } from "./docConfig";
import { getDoc } from "./docApi";
import { erpErrorMessage } from "./errors";
import { blankLine as newLine, resolveTypedRows } from "./lines";
import { dollarsToMinor, fmtQty, isQty, minorToDollars } from "./qty";
import { useErpFlags } from "./useErpFlags";
import { useErpOptions } from "./useErpOptions";
import { type DocWarning, warningList, warningText } from "./warnings";
import "./erp.css";

/**
 * 單據頁的共同做法：沒有 id 是清單，`new` 是新增，其餘是單據。表頭欄位、明細欄位與轉單按鈕由
 * `cfg` 描述，特別的畫面（盤點卡片、單位切換、報價提示）以 slot 補。寫入一律經 `store.run`，
 * 修改與動作帶 `If-Match-Record`；後端的錯誤訊息原樣顯示。
 *
 * - 系統帶入的明細（`line_kind` 不是 `item`，例如平台折扣的調整列）不能編輯，存檔時也不送出，由後端自己帶；
 * - 寫入後到重新讀取完成前，所有按鈕都停用（避免拿舊的 row_version 再送一次）；
 * - 主要動作與替代做法只在後端有給（目前的使用者可以執行）時才出現；表單與新增按鈕依頁面的寫入權限。
 */
const props = defineProps<{ cfg: DocConfig; lead?: string }>();

type Row = EditableLine & { raw?: Record<string, unknown>; [k: string]: unknown };

const blankLine = (): Row => newLine() as Row;
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
const { can } = usePermissions();
const flags = useErpFlags();

const docId = computed(() => String(route.params.id ?? ""));
const isNew = computed(() => docId.value === "new");
const doc = ref<DocOut | null>(null);
const loadError = ref("");
const error = ref("");
const errorCode = ref("");
const warnings = ref<DocWarning[]>([]);
/**
 * 寫入回應（或轉單帶來）的提醒。有些提醒只在那次回應出現（例如過帳時的 `month_end_negative`），
 * 單據重新讀取後仍要看得到，直到下一次寫入或換單據。
 */
const sticky = ref<DocWarning[]>([]);
const form = reactive<Record<string, unknown>>({});
/** 讀進來時的表頭值；使用者清空原本有值的欄位時要送 null（不送就不會清掉）。 */
const original: Record<string, unknown> = {};
const lines = ref<Row[]>([blankLine()]);
const snapshot = ref("");
const lineSnapshot = ref("");
const voiding = ref(false);
const voidReason = ref("");
/** 使用者實際改過的欄位（`sendIfChanged` 的欄位沒改過就不送）。 */
const changed = reactive(new Set<string>());
/** `item` 欄位的顯示文字（已存單據的商品編號與名稱，或使用者這次選的商品）。 */
const itemText = reactive<Record<string, string>>({});
let seq = 0;

/** 寫入加上重新讀取的整段期間；期間內所有按鈕停用。 */
const inflight = ref(0);
const busy = computed(() => store.busy || inflight.value > 0);
async function act<T>(fn: () => Promise<T>, fallback: T): Promise<T> {
  if (busy.value) return fallback;
  inflight.value += 1;
  try {
    return await fn();
  } finally {
    inflight.value -= 1;
  }
}

const NEW_DOC: DocOut = {
  id: "",
  kind: props.cfg.kind,
  doc_no: "新單據",
  doc_date: "",
  status: "draft",
  status_label: "尚未儲存",
  row_version: 0,
  notes: null,
  lines: [],
  flow: [],
  void: { allowed: false, reason: null, alternative: null },
  next_action: null,
};
const shell = computed(() => doc.value ?? NEW_DOC);
const linesMode = computed(() => props.cfg.lines ?? "editor");
const canWrite = computed(() => can(props.cfg.writePermission));
const editable = computed(() => canWrite.value && (isNew.value || (doc.value !== null && (props.cfg.draftStatuses ?? ["draft"]).includes(doc.value.status))));
const showWarehouse = computed(() => flags.multiWarehouse.value && props.cfg.lineWarehouse !== false);
const lineWarehouseLabel = computed(() => (props.cfg.headerFields.some((f) => f.type === "warehouse") ? "（同表頭倉庫）" : "（請選擇）"));
const columns = computed<LineColumn[]>(() => props.cfg.columns);

/** 系統帶入的明細（例如平台折扣），不是使用者輸入的商品列。 */
const isFixed = (raw: Record<string, unknown>): boolean => typeof raw.line_kind === "string" && raw.line_kind !== "item";

function lineText(raw: Record<string, unknown>): string {
  const named = [raw.item_code, raw.item_name].filter((x) => typeof x === "string" && x).join(" ");
  return named || (typeof raw.description === "string" ? raw.description : "");
}

function toRow(raw: Record<string, unknown>): Row {
  const row: Row = {
    ...blankLine(),
    item_id: typeof raw.item_id === "string" ? raw.item_id : null,
    text: lineText(raw),
    qty: raw.qty === undefined || raw.qty === null ? "" : String(raw.qty),
    unit_price: props.cfg.priceField ? minorToDollars(raw[props.cfg.priceField] as number | null | undefined) : "",
    warehouse_id: typeof raw.warehouse_id === "string" ? raw.warehouse_id : "",
    lot_no: typeof raw.lot_no === "string" ? raw.lot_no : "",
    allowance: raw.allowance === undefined || raw.allowance === null ? "" : String(raw.allowance),
    raw,
  };
  for (const k of props.cfg.keepKeys ?? []) if (raw[k] !== undefined) row[k] = raw[k];
  return row;
}

function toRows(rawLines: Record<string, unknown>[]): Row[] {
  const rows = rawLines.filter((raw) => !isFixed(raw)).map(toRow);
  return rows.length ? rows : [blankLine()];
}

/** 唯讀表格：全部明細（含系統帶入的列）。 */
const viewRows = computed<Row[]>(() => (doc.value?.lines ?? []).map(toRow));
/** 編輯中顯示的系統帶入列。 */
const fixedLines = computed(() => (doc.value?.lines ?? []).filter(isFixed));

function linesKey(): string {
  return JSON.stringify(lines.value.map(({ raw: _raw, key: _key, ...rest }) => rest));
}
function currentSnapshot(): string {
  return JSON.stringify([form, linesKey()]);
}
const dirty = computed(() => snapshot.value !== currentSnapshot() || (props.cfg.extraDirty?.(form) ?? false));

function fillForm(d: DocOut | null): void {
  for (const f of props.cfg.headerFields) {
    const v = d?.[f.key];
    changed.delete(f.key);
    if (f.type === "item") itemText[f.key] = d && f.savedText ? f.savedText(d) : "";
    if (f.type === "money") form[f.key] = typeof v === "number" ? minorToDollars(v) : (f.default ?? "");
    else if (f.type === "qty") form[f.key] = v === null || v === undefined ? (f.default ?? "") : fmtQty(String(v));
    else form[f.key] = f.type === "checkbox" ? Boolean(v ?? f.default ?? false) : v === null || v === undefined ? (f.default ?? "") : String(v);
    original[f.key] = form[f.key];
  }
  defaultWarehouses();
}

/** 新單據必填的倉庫欄位：公司只有一個倉庫時直接選好。 */
function defaultWarehouses(): void {
  if (!isNew.value) return;
  const list = flags.warehouses.value;
  if (list.length !== 1) return;
  for (const f of props.cfg.headerFields) if (f.type === "warehouse" && f.required && !form[f.key]) form[f.key] = list[0].id;
}
watch(
  () => flags.warehouses.value,
  () => {
    const wasClean = snapshot.value === currentSnapshot();
    defaultWarehouses();
    if (wasClean) snapshot.value = currentSnapshot();
  },
);

function queryWarnings(): DocWarning[] {
  const w = route.query.warn;
  const list = Array.isArray(w) ? w : typeof w === "string" ? [w] : [];
  return list.filter((x): x is string => typeof x === "string" && x !== "").map((label) => ({ label }));
}

async function load(keepError = false): Promise<void> {
  const mine = ++seq;
  loadError.value = "";
  if (!keepError) {
    error.value = "";
    errorCode.value = "";
  }
  voiding.value = false;
  if (!docId.value) {
    doc.value = null;
    return;
  }
  if (isNew.value) {
    doc.value = null;
    fillForm(null);
    lines.value = [blankLine()];
    props.cfg.onLoad?.(null);
    snapshot.value = currentSnapshot();
    lineSnapshot.value = linesKey();
    return;
  }
  try {
    const d = await getDoc<DocOut>(props.cfg.base, docId.value);
    if (mine !== seq) return;
    doc.value = d;
    warnings.value = [...warningList(d.warnings), ...sticky.value];
    fillForm(d);
    lines.value = toRows(d.lines);
    props.cfg.onLoad?.(d);
    snapshot.value = currentSnapshot();
    lineSnapshot.value = linesKey();
  } catch (err) {
    if (mine === seq) {
      doc.value = null;
      loadError.value = erpErrorMessage(err);
    }
  }
}
watch(
  docId,
  () => {
    sticky.value = queryWarnings();
    warnings.value = sticky.value;
    void load();
  },
  { immediate: true },
);

function fail(): void {
  const e = store.lastError;
  errorCode.value = e instanceof ApiError ? e.code : "";
  error.value = e ? erpErrorMessage(e) : store.error;
  if (errorCode.value && editable.value) props.cfg.onError?.(errorCode.value, setField);
}

interface WriteResult { result: string | null; warnings?: DocWarning[] }

/** 以目前單據的 row_version 送出一個寫入；成功回傳結果，失敗顯示後端訊息並回傳 null。 */
async function write(method: "POST" | "PATCH", path: string, body: unknown, withVersion = true): Promise<WriteResult | null> {
  if (store.busy) return null;
  error.value = "";
  errorCode.value = "";
  const res = await store.run<WriteResult>(method, path, body, withVersion && doc.value ? { localError: true, recordVersion: doc.value.row_version } : { localError: true });
  if (res === null) {
    fail();
    return null;
  }
  sticky.value = warningList(res.warnings);
  if (sticky.value.length) warnings.value = sticky.value;
  return res;
}

function headerBody(creating: boolean): Record<string, unknown> | null {
  const out: Record<string, unknown> = {};
  for (const f of props.cfg.headerFields) {
    if (creating === false && f.createOnly) continue;
    if (f.sendIfChanged && !changed.has(f.key)) continue;
    if (!fieldShown(f)) continue;
    const v = form[f.key];
    if (f.type === "checkbox") out[f.key] = Boolean(v);
    else if (v === "" || v === undefined) {
      // 原本有值、使用者清空：送 null 讓後端清掉（新單據沒填就不送）
      if (!creating && original[f.key] !== "" && original[f.key] !== undefined) out[f.key] = null;
      continue;
    } else if (f.type === "number") {
      if (!/^\d+(\.\d{1,2})?$/.test(String(v).trim())) {
        error.value = `「${f.label}」請輸入數字（最多兩位小數）。`;
        return null;
      }
      out[f.key] = Number(String(v).trim());
    } else if (f.type === "money") {
      const minor = dollarsToMinor(String(v));
      if (minor === null) {
        error.value = `「${f.label}」請輸入金額（元，最多兩位小數）。`;
        return null;
      }
      out[f.key] = minor;
    } else if (f.type === "qty") {
      const q = String(v).trim();
      if (!isQty(q, true)) {
        error.value = `「${f.label}」要是大於 0 的數字（最多 4 位小數）。`;
        return null;
      }
      out[f.key] = q;
    } else out[f.key] = v;
  }
  return out;
}

/** 輸入了商品編號或條碼卻沒有選定商品的列，存檔前以完全相符比對帶入（找不到的標紅）。 */
async function resolveTyped(): Promise<boolean> {
  try {
    lines.value = await resolveTypedRows(lines.value, (hit) => ({ item_type: hit.item_type, tax_type: hit.tax_type }));
    return true;
  } catch (err) {
    error.value = erpErrorMessage(err);
    return false;
  }
}

function lineBody(): Record<string, unknown>[] | null {
  const out: Record<string, unknown>[] = [];
  const filled = lines.value.filter((l) => !(l.raw && isFixed(l.raw)) && (l.text.trim() || l.item_id || l.qty));
  for (let i = 0; i < filled.length; i++) {
    const l = filled[i];
    const n = i + 1;
    if (!l.item_id) {
      error.value = `第 ${n} 列還沒有選定商品，請輸入商品編號或條碼。`;
      return null;
    }
    const allowance = (l.allowance ?? "").trim();
    if (allowance !== "" && (!/^\d+(\.\d{1,2})?$/.test(allowance) || !(Number(allowance) >= 0))) {
      error.value = `第 ${n} 列的折讓金額格式不對，請輸入元（最多兩位小數）。`;
      return null;
    }
    const zeroOk = props.cfg.allowZeroQty && /^0+(\.0{1,4})?$/.test(l.qty) && Number(allowance) > 0;
    if (!zeroOk && !isQty(l.qty, props.cfg.allowFraction ?? false)) {
      error.value = props.cfg.allowZeroQty
        ? `第 ${n} 列的數量要大於 0；只退差額（折讓）的列請填 0，並填寫折讓金額。`
        : `第 ${n} 列的數量要是大於 0 的${props.cfg.allowFraction ? "數字（最多 4 位小數）" : "整數"}。`;
      return null;
    }
    const row: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(props.cfg.lineDefaults ?? {})) row[k] = v;
    for (const k of props.cfg.keepKeys ?? []) if (l[k] !== undefined && l[k] !== null) row[k] = l[k];
    row.item_id = l.item_id;
    row.qty = l.qty;
    if (allowance !== "") row.allowance = allowance;
    if (props.cfg.priceField && l.unit_price !== "") {
      const minor = dollarsToMinor(l.unit_price);
      if (minor === null) {
        error.value = `第 ${n} 列的金額格式不對，請輸入元（最多兩位小數）。`;
        return null;
      }
      row[props.cfg.priceField] = minor;
    }
    if (l.warehouse_id && props.cfg.lineWarehouse !== false) row.warehouse_id = l.warehouse_id;
    if (l.lot_no) row.lot_no = l.lot_no;
    const bad = props.cfg.checkLine?.(row, i, l) ?? null;
    if (bad) {
      error.value = bad;
      return null;
    }
    out.push(row);
  }
  return out;
}

function missingHeader(): string | null {
  for (const f of props.cfg.headerFields) {
    if (f.required && fieldShown(f) && (isNew.value || !f.createOnly) && (form[f.key] === "" || form[f.key] === undefined || form[f.key] === null)) return `請先填寫「${f.label}」。`;
  }
  return null;
}

async function save(): Promise<boolean> {
  error.value = "";
  errorCode.value = "";
  const missing = missingHeader();
  if (missing) {
    error.value = missing;
    return false;
  }
  const head = headerBody(isNew.value);
  if (head === null) return false;
  let body: Record<string, unknown> = head;
  // 既有單據只有明細真的改過才送明細（整份取代；系統帶入的列由後端自己保留或重帶）
  if (linesMode.value === "editor" && (isNew.value || linesKey() !== lineSnapshot.value)) {
    if (!(await resolveTyped())) return false;
    const rows = lineBody();
    if (rows === null) return false;
    if (rows.length === 0) {
      error.value = "請至少填一列明細。";
      return false;
    }
    body = { ...body, lines: rows };
  }
  const extra = (await props.cfg.extraBody?.(isNew.value, form)) ?? {};
  if (typeof extra === "string") {
    error.value = extra;
    return false;
  }
  body = { ...body, ...extra };
  if (isNew.value) {
    const res = await write("POST", props.cfg.base, props.cfg.buildCreate ? props.cfg.buildCreate(body, (body.lines as Record<string, unknown>[]) ?? []) : body, false);
    if (!res?.result) return false;
    await router.push(`${props.cfg.path}/${encodeURIComponent(res.result)}`);
    return true;
  }
  const res = await write("PATCH", `${props.cfg.base}/${encodeURIComponent(docId.value)}`, body);
  if (!res) return false;
  await load();
  return true;
}

/** 動作（過帳、確認、轉單…）。有未儲存的修改時先儲存。 */
async function runVerb(verb: string, body: Record<string, unknown> = {}): Promise<boolean> {
  if (!doc.value) return false;
  if (editable.value && dirty.value && !(await save())) return false;
  const res = await write("POST", `${props.cfg.base}/${encodeURIComponent(docId.value)}/${verb}`, body);
  if (!res) {
    await load(true);
    return false;
  }
  const target = props.cfg.verbNavigate?.[verb];
  if (target && res.result) {
    await router.push(`${target}/${encodeURIComponent(res.result)}`);
    return true;
  }
  await load();
  return true;
}

/** 以目前的 row_version 直接 PATCH（盤點卡片逐項輸入用），成功後重新讀取。 */
async function patchDoc(body: unknown): Promise<boolean> {
  if (!doc.value) return false;
  const res = await write("PATCH", `${props.cfg.base}/${encodeURIComponent(docId.value)}`, body);
  await load();
  return res !== null;
}

async function convert(spec: ConvertSpec): Promise<void> {
  if (!doc.value) return;
  const res = await write("POST", spec.base, spec.body(doc.value), false);
  if (!res?.result) return;
  const warn = warningList(res.warnings).map(warningText);
  await router.push({ path: `${spec.path}/${encodeURIComponent(res.result)}`, query: warn.length ? { warn } : {} });
}

// 畫面上的按鈕一律經 act：寫入加重新讀取完成前不接受下一個動作
const doRun = (verb: string, body: Record<string, unknown> = {}): Promise<boolean> => act(() => runVerb(verb, body), false);
const doSave = (): Promise<boolean> => act(save, false);
const doPatch = (body: unknown): Promise<boolean> => act(() => patchDoc(body), false);
const doConvert = (spec: ConvertSpec): Promise<void> => act(() => convert(spec), undefined);
const reload = (): Promise<void> => act(() => load(), undefined);

/**
 * 建立下游單據的動作來自後端的 `create_actions`（已依目前身分過濾）；頁面設定的 `createActions`
 * 只提供 POST 目標與頁面網址。沒有 `next_action` 時，後端清單的第一個建立動作就是主要按鈕。
 * 頁面不認得的種類照樣顯示（按鈕停用並說明），不默默拿掉，也不讓下一個動作頂替成主要按鈕。
 */
type CreateAction = { kind: string; label: string; unsupported: boolean };
const createList = computed<CreateAction[]>(() => {
  const list = doc.value?.create_actions;
  if (!Array.isArray(list)) return [];
  return list
    .filter((a) => a && typeof a.kind === "string")
    .map((a) => ({ kind: a.kind, label: a.label, unsupported: !props.cfg.createActions?.[a.kind] }));
});
const primaryCreate = computed(() => (doc.value && !doc.value.next_action ? (createList.value[0] ?? null) : null));
const otherCreates = computed(() => createList.value.filter((a) => a !== primaryCreate.value));
function doCreate(kind: string): void {
  const spec = props.cfg.createActions?.[kind];
  if (spec) void doConvert(spec);
}

function onAlternative(kind: string): void {
  const alt = doc.value?.void.alternative;
  if (alt?.verb) {
    void doRun(alt.verb);
    return;
  }
  const spec = props.cfg.alternatives?.[kind];
  if (spec) void doConvert(spec);
}

async function confirmVoid(): Promise<void> {
  const reason = voidReason.value.trim();
  if (!reason) {
    error.value = "請寫下作廢原因。";
    return;
  }
  if (await doRun("void", { reason })) {
    voiding.value = false;
    voidReason.value = "";
  }
}

function setLine(i: number, change: Record<string, unknown>): void {
  lines.value = lines.value.map((l, idx) => (idx === i ? { ...l, ...change } : l));
}

/** 次要動作來自後端的 `secondary_actions`（已依目前身分過濾）；與主要動作重複的不再列出。 */
const secondary = computed(() => {
  const list = doc.value?.secondary_actions;
  if (!doc.value || !Array.isArray(list)) return [];
  const own = new Set(props.cfg.pageVerbs ?? []);
  return (list as { verb: string; label: string }[]).filter((a) => a && typeof a.verb === "string" && a.verb !== doc.value!.next_action?.verb && !own.has(a.verb));
});
const warningLines = computed(() => [...new Set(warnings.value.map(warningText))]);
const converts = computed(() => (doc.value && canWrite.value ? (props.cfg.converts?.(doc.value) ?? []) : []));
const canVoid = computed(() => doc.value !== null && doc.value.void.allowed && canWrite.value);

function money(n: unknown): string {
  const v = Number(n);
  return Number.isInteger(v) ? formatTwd(v) : `NT$ ${v.toFixed(2)}`;
}
const cents = (n: unknown): string => formatCents(Number(n));
/** 成本與毛利：沒有 cost:read 時後端不輸出這個鍵（不顯示）；有鍵但是 null 表示還沒結算出成本。 */
const NO_COST = "月結後才有成本";
const hasKey = (k: string): boolean => doc.value !== null && doc.value[k] !== undefined;
const costText = (n: unknown): string => (typeof n === "number" ? cents(n) : NO_COST);
const hasLineCost = computed(() => (doc.value?.lines ?? []).some((l) => l.cost_minor !== undefined));
const lineCost = (l: Row): string => (typeof l.raw?.cost_minor === "number" ? cents(l.raw.cost_minor) : "—");

/** 價格規則：列出套用了規則（或使用者取消套用）的列。 */
const ruleRows = computed(() =>
  lines.value
    .map((l, i) => ({ l, i, label: typeof l.raw?.applied_rule_label === "string" ? l.raw.applied_rule_label : "" }))
    .filter((r) => r.label || r.l.remove_rule === true),
);
const hasRuleColumn = computed(() => !!props.cfg.priceRules && viewRows.value.some((l) => l.raw?.applied_rule_label || l.raw?.remove_rule === true));
function ruleText(raw: Record<string, unknown> | undefined): string {
  if (!raw) return "";
  if (raw.remove_rule === true) return "不套用價格規則";
  return typeof raw.applied_rule_label === "string" ? raw.applied_rule_label : "";
}
/** 「不套用」：不送單價與規則給的折扣，後端改用商品售價；取消勾選則存檔時重新套用規則。 */
function toggleRule(i: number, off: boolean): void {
  setLine(i, off ? { remove_rule: true, unit_price: "", discount_pct: null } : { remove_rule: false });
}

function partyLabel(f: HeaderField): string | null {
  const name = f.type === "supplier" ? doc.value?.supplier_name : f.type === "customer" ? doc.value?.customer_name : null;
  return typeof name === "string" && name ? name : null;
}
/** `optionsFrom` 的欄位：選項來自後端 `/erp/options`（有這種欄位才讀）。 */
const erpOptions = useErpOptions({ immediate: false });
if (props.cfg.headerFields.some((f) => f.optionsFrom)) onMounted(() => void erpOptions.reload());
function selectOptions(f: HeaderField): { value: string; label: string }[] {
  if (f.type === "warehouse") return flags.warehouses.value.map((w) => ({ value: w.id, label: w.name }));
  if (f.optionsFrom) return erpOptions.options.value[f.optionsFrom];
  return f.options ?? [];
}
function emptyLabel(f: HeaderField): string {
  if (f.emptyLabel) return f.emptyLabel;
  if (f.type === "warehouse" && !f.required) return "（不指定）";
  return "（請選擇）";
}
function fieldContext(): FieldContext {
  return { form, doc: doc.value, hasLotItems: flags.hasLotItems.value };
}
/** 欄位是否在畫面上（依表單值的條件）；不顯示的欄位不檢查必填也不送出。 */
function fieldShown(f: HeaderField): boolean {
  return f.visibleIf ? f.visibleIf(fieldContext()) : true;
}
function fieldVisible(f: HeaderField): boolean {
  if (!fieldShown(f)) return false;
  if (f.type === "warehouse" && !f.always) return flags.multiWarehouse.value;
  return true;
}
function fieldBad(f: HeaderField): true | undefined {
  return f.errorCodes?.includes(errorCode.value) ? true : undefined;
}
function setItem(f: HeaderField, picked: { id: string; text: string } | null): void {
  form[f.key] = picked?.id ?? "";
  itemText[f.key] = picked?.text ?? "";
  changed.add(f.key);
  void f.onPick?.(picked?.id ?? null, setField);
}
/** 頁面的預填（`onPick`、`onError`）：填進表單並當作使用者改過。 */
function setField(key: string, value: unknown): void {
  form[key] = value;
  changed.add(key);
}
function setParty(f: HeaderField, value: string): void {
  form[f.key] = value;
  changed.add(f.key);
}
/** 新單據選了供應商或客戶後，「單價已含稅」依對方的交易資料預填（使用者沒改過才預填，也不會送出）。 */
watch(
  () => [form.supplier_id, form.customer_id] as const,
  async ([supplier, customer]) => {
    if (!isNew.value || changed.has("price_includes_tax") || !("price_includes_tax" in form)) return;
    const url = supplier ? `/api/v1/purchasing/suppliers/${encodeURIComponent(String(supplier))}` : customer ? `/api/v1/crm/customers/${encodeURIComponent(String(customer))}/profile` : "";
    if (!url) return;
    try {
      const res = await get<{ price_includes_tax?: boolean; profile?: { price_includes_tax?: boolean } | null }>(url);
      const v = res.profile?.price_includes_tax ?? res.price_includes_tax;
      if (typeof v === "boolean" && !changed.has("price_includes_tax")) form.price_includes_tax = v;
    } catch {
      /* 讀不到就維持預設 */
    }
  },
);

defineExpose({ runVerb: doRun, patchDoc: doPatch, reload });
</script>

<template>
  <div class="ppage" :data-testid="`page-${cfg.kind}`">
    <template v-if="!docId">
      <PageHead code="DOC" :title="cfg.title" :lead="lead ?? ''">
        <RouterLink v-if="canWrite && !cfg.noCreate" :to="`${cfg.path}/new`" class="btn btn--primary" data-testid="doc-create">新增{{ cfg.title }}</RouterLink>
        <ListExportButton v-if="cfg.listExport" :url="cfg.listExport.url" :filename="cfg.listExport.filename" />
      </PageHead>
      <section class="ppage__section">
        <DocList :base="cfg.base" :kind="cfg.kind" />
      </section>
    </template>
    <template v-else>
      <p v-if="loadError" class="ppage__error" role="alert" data-testid="doc-load-error">{{ loadError }}</p>
      <DocPage v-else-if="doc || isNew" :doc="shell" :title="doc && cfg.titleOf ? cfg.titleOf(doc) : cfg.title" :busy="busy" :fallback="primaryCreate" @action="doRun($event)" @fallback="primaryCreate && doCreate(primaryCreate.kind)">
        <template #header>
          <slot name="header-extra" :doc="doc" :form="form" :run="doRun" :reload="reload" :editable="editable" :error-code="errorCode" :can-write="canWrite" :busy="busy" />
          <ul v-if="warningLines.length" class="ppage__list" data-testid="doc-warnings">
            <li v-for="w in warningLines" :key="w" class="ppage__meta">{{ w }}</li>
          </ul>
          <form class="ppage__form" novalidate data-testid="doc-form" @submit.prevent="doSave">
            <template v-for="f in cfg.headerFields" :key="f.key">
              <label v-if="fieldVisible(f)" class="field" :class="{ 'erp-field--bad': fieldBad(f) }">
                <span class="field__label">{{ f.label }}{{ f.required ? " *" : "" }}</span>
                <input v-if="f.type === 'checkbox'" v-model="form[f.key]" type="checkbox" @change="changed.add(f.key)" :disabled="!editable || (f.createOnly && !isNew)" :aria-invalid="fieldBad(f)" :data-testid="`hdr-${f.key}`" />
                <textarea v-else-if="f.type === 'textarea'" v-model="form[f.key] as string" :disabled="!editable" :aria-invalid="fieldBad(f)" :data-testid="`hdr-${f.key}`" />
                <ItemPicker
                  v-else-if="f.type === 'item' && editable && !(f.createOnly && !isNew)"
                  :model-value="(form[f.key] as string) || null"
                  :text="itemText[f.key]"
                  :label="f.label"
                  @select="setItem(f, $event)"
                />
                <input v-else-if="f.type === 'item'" :value="itemText[f.key]" type="text" disabled :data-testid="`hdr-${f.key}`" />
                <PartyPicker
                  v-else-if="f.type === 'supplier' || f.type === 'customer'"
                  :kind="f.type"
                  :model-value="String(form[f.key] ?? '')"
                  :saved-label="partyLabel(f)"
                  :disabled="!editable || (f.createOnly && !isNew)"
                  :empty-label="emptyLabel(f)"
                  :testid="`hdr-${f.key}`"
                  @update:model-value="setParty(f, $event)"
                />
                <select v-else-if="f.type === 'select' || f.type === 'warehouse'" v-model="form[f.key]" :disabled="!editable || (f.createOnly && !isNew)" :aria-invalid="fieldBad(f)" :data-testid="`hdr-${f.key}`">
                  <option value="">{{ emptyLabel(f) }}</option>
                  <option v-for="o in selectOptions(f)" :key="o.value" :value="o.value">{{ o.label }}</option>
                </select>
                <input
                  v-else
                  v-model="form[f.key] as string"
                  :type="f.type === 'date' ? 'date' : 'text'"
                  :inputmode="f.type === 'number' || f.type === 'money' || f.type === 'qty' ? 'decimal' : undefined"
                  :disabled="!editable || (f.createOnly && !isNew)"
                  :aria-invalid="fieldBad(f)"
                  :data-testid="`hdr-${f.key}`"
                />
                <span v-if="f.hint" class="field__hint">{{ f.hint }}</span>
              </label>
            </template>
          </form>
        </template>
        <template #lines>
          <slot v-if="linesMode === 'custom'" name="lines" :doc="doc" :form="form" :editable="editable" :patch="doPatch" :reload="reload" :busy="busy" :can-write="canWrite" />
          <template v-else-if="linesMode === 'editor'">
            <template v-if="editable">
              <LineEditor v-model="lines" :columns="columns" :show-warehouse="showWarehouse" :warehouse-empty-label="lineWarehouseLabel" :show-lot="flags.hasLotItems.value" :warehouses="flags.warehouses.value" :allow-fraction="cfg.allowFraction" :allow-zero="cfg.allowZeroQty" />
              <ul v-if="cfg.priceRules && ruleRows.length" class="ppage__list" data-testid="price-rules">
                <li v-for="r in ruleRows" :key="r.l.key" class="ppage__row">
                  <span class="ppage__name">{{ r.l.text || `第 ${r.i + 1} 列` }}</span>
                  <span class="ppage__meta" :data-testid="`rule-label-${r.i}`">{{ r.l.remove_rule === true ? "不套用價格規則（存檔後改用商品售價）" : `價格規則：${r.label}` }}</span>
                  <label class="ppage__check"><input type="checkbox" :checked="r.l.remove_rule === true" :data-testid="`rule-off-${r.i}`" @change="toggleRule(r.i, ($event.target as HTMLInputElement).checked)" /> 不套用</label>
                </li>
              </ul>
              <ul v-if="fixedLines.length" class="ppage__list" data-testid="fixed-lines">
                <li v-for="(f, i) in fixedLines" :key="String(f.id ?? i)" class="ppage__row">
                  <span class="ppage__name">{{ lineText(f) || "調整" }}</span>
                  <span class="ppage__meta"><template v-if="typeof f.amount_minor === 'number'">{{ cents(f.amount_minor) }}　</template>系統自動帶入，不能修改</span>
                </li>
              </ul>
            </template>
            <table v-else class="erp-lines" data-testid="doc-lines">
              <thead>
                <tr>
                  <th>商品</th>
                  <th v-for="c in columns" :key="c.key">{{ c.label }}</th>
                  <th v-if="hasRuleColumn">價格規則</th>
                  <th v-if="hasLineCost">成本</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(l, i) in viewRows" :key="l.key">
                  <td>{{ l.text }}</td>
                  <td v-for="c in columns" :key="c.key">{{ c.key === "qty" ? fmtQty(l.qty) : l[c.key] }}</td>
                  <td v-if="hasRuleColumn" :data-testid="`line-rule-${i}`">{{ ruleText(l.raw) }}</td>
                  <td v-if="hasLineCost" :data-testid="`line-cost-${i}`">{{ lineCost(l) }}</td>
                </tr>
              </tbody>
            </table>
            <slot name="after-lines" :doc="doc" :form="form" :lines="lines" :set-line="setLine" :editable="editable" />
          </template>
          <p v-if="doc && doc.total !== undefined && doc.total !== null" class="ppage__meta" data-testid="doc-total">
            <template v-if="doc.net !== undefined">未稅 {{ money(doc.net) }}　稅額 {{ money(doc.tax) }}　</template>合計 {{ money(doc.total) }}
          </p>
          <p v-if="hasKey('total_cost_minor')" class="ppage__meta" data-testid="doc-cost">成本 {{ costText(doc!.total_cost_minor) }}</p>
          <p v-if="hasKey('gross_margin_minor')" class="ppage__meta" data-testid="doc-margin">毛利 {{ costText(doc!.gross_margin_minor) }}</p>
          <p v-if="error" class="ppage__error" role="alert" data-testid="doc-error">{{ error }}</p>
          <slot name="actions" :doc="doc" :run="doRun" :error-code="errorCode" :busy="busy" :can-write="canWrite" />
          <div class="ppage__actions">
            <button v-if="editable && (linesMode !== 'custom' || isNew || cfg.extraBody)" type="button" class="btn" :disabled="busy" data-testid="doc-save" @click="doSave">儲存</button>
            <button v-for="a in secondary" :key="a.verb" type="button" class="btn" :disabled="busy" :data-testid="`verb-${a.verb}`" @click="doRun(a.verb)">{{ a.label }}</button>
            <button v-for="a in otherCreates" :key="a.kind" type="button" class="btn" :disabled="busy || a.unsupported" :title="a.unsupported ? UNSUPPORTED_HINT : undefined" :data-testid="`create-${a.kind}`" @click="doCreate(a.kind)">{{ a.label }}</button>
            <button v-for="c in converts" :key="c.key" type="button" class="btn" :disabled="busy" :data-testid="`convert-${c.key}`" @click="doConvert(c)">{{ c.label }}</button>
            <button v-if="canVoid && !voiding" type="button" class="btn btn--ghost" :disabled="busy" data-testid="doc-void" @click="voiding = true">作廢</button>
          </div>
          <div v-if="voiding" class="erp-void" data-testid="void-form">
            <label class="field">
              <span class="field__label">作廢原因 *</span>
              <input v-model="voidReason" type="text" maxlength="200" data-testid="void-reason" />
            </label>
            <div class="ppage__actions">
              <button type="button" class="btn btn--primary" :disabled="busy" data-testid="void-confirm" @click="confirmVoid">確定作廢</button>
              <button type="button" class="btn btn--ghost" @click="voiding = false">取消</button>
            </div>
          </div>
          <VoidPanel v-if="doc" :void="doc.void" :busy="busy" @alternative="onAlternative" />
        </template>
      </DocPage>
      <p v-else class="ppage__meta">讀取中…</p>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
