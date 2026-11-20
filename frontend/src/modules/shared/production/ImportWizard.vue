<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { ApiError, get } from "../../../api/client";
import { downloadFile } from "../../../lib/download";
import { formatDate } from "../../../lib/format";
import { useWorkspaceStore } from "../../../stores/workspace";
import ItemForm from "../../inventory/production/ItemForm.vue";
import { erpErrorMessage, staleAfter } from "./errors";
import { importPoll } from "./importPoll";
import { problemText } from "./importProblems";
import "./erp.css";

/**
 * 檔案匯入精靈：選檔 → （第一次）指定每一欄是什麼 → 預檢結果與逐列處理 → 確認匯入。
 * 後端的批次輸出見 platform/fileimport/service.batch_out；欄位定義與選項名稱全部來自批次輸出的 `fields`。
 *
 * 選用的 props（「從舊系統搬資料」精靈用）：
 * - `templateUrl`：選檔前多一個「下載範本」。
 * - `existingPolicy`：顯示「已存在的資料：略過（預設）／用檔案內容更新」（只在種類的
 *   `info.params_editable` 為 true 時；期初資料不提供更新），選項放進上傳參數 `existing_policy`；
 *   上傳後再改時呼叫批次的 `params` 並重跑預檢。
 * - `background`：背景寫入的種類，確認前提示匯入期間其他同仁的存檔會稍等。
 * - `resumeId`：打開既有的批次（例如還在寫入中或寫入失敗的批次），不從選檔開始。
 * 確認後批次是 `committing`（背景寫入）時每 2 秒讀一次，直到 `committed`（完成，事件 `done`）或
 * `failed`（顯示 `commit_error` 的訊息與「重新檢查」，事件 `failed`）。批次 `allow_partial === false` 時不提供略過列
 * （只匯入沒有問題的列）。問題說明一律是後端的 `message`（裁定 R-15），前端只加列與欄。
 */
const props = defineProps<{ kind: string; params: Record<string, unknown>; templateUrl?: string; templateName?: string; existingPolicy?: boolean; background?: boolean; resumeId?: string }>();
const emit = defineEmits<{ done: [batch: Batch]; failed: [batch: Batch] }>();

interface Row { row_no: number; level: string | null; code: string | null; params: Record<string, unknown>; skipped: boolean; message?: string | null }
export interface ImportField { key: string; label: string; required: boolean; type: string; options: { value: string; label: string }[] | null }
export interface Batch {
  id: string;
  kind: string;
  status: "needs_mapping" | "checked" | "committed" | string;
  file_name: string;
  header_row: number;
  headers: string[];
  preview: string[][];
  mapping: Record<string, number>;
  unmapped_required: string[];
  enum_values: Record<string, Record<string, string>>;
  enum_unmapped: Record<string, string[]>;
  summary: { ok: number; warning: number; error: number; existing: number };
  counts: { total: number; skipped: number };
  rows: Row[];
  fields: ImportField[];
  notices?: string[];
  previous_upload: { at: string; by_name: string | null } | null;
  result?: Record<string, unknown> | null;
  commit_result?: unknown;
  params?: Record<string, unknown>;
  /** 背景寫入失敗的原因（`failed` 時；`row_no` 是失敗的列）。 */
  commit_error?: { code?: string; message?: string; row_no?: number | null } | null;
  /** 這一類資料能不能只匯入沒有問題的列（略過有問題的列）。 */
  allow_partial?: boolean;
}

const API = "/api/v1/imports";
const MAX_BYTES = 20 * 1024 * 1024;
const LIST_CAP = 50;
const store = useWorkspaceStore();

const batch = ref<Batch | null>(null);
const remap = ref(false);
const error = ref("");
const notice = ref("");
const dragging = ref(false);
const draft = reactive<{ columns: Record<string, number>; enums: Record<string, Record<string, string>> }>({ columns: {}, enums: {} });
const itemForm = ref<{ row: number; prefill: { code?: string; barcode?: string } } | null>(null);
/** 已存在的資料怎麼處理（`existingPolicy` 時）：略過或用檔案內容更新。 */
const policy = ref<"skip" | "update">("skip");
/** 顯示「已存在的資料」選項：頁面要（`existingPolicy`），而且後端說這個種類可以修改匯入選項。 */
const policyShown = computed(() => props.existingPolicy === true && kindInfo.value?.params_editable === true);
const uploadParams = computed<Record<string, unknown>>(() => (policyShown.value ? { ...props.params, existing_policy: policy.value } : props.params));

/** 這個種類接受的副檔名與白話說明（`GET /imports/{kind}/info`，後端是唯一來源；讀不到時不在前端擋，交給後端判斷）。 */
interface KindInfo { extensions: string[]; formats_label: string; params_editable?: boolean }
const kindInfo = ref<KindInfo | null>(null);
const accept = computed(() => (kindInfo.value?.extensions ?? []).join(","));
const formatsText = computed(() => (kindInfo.value ? `可以匯入 ${kindInfo.value.formats_label}` : "可以匯入試算表匯出的檔案"));
function acceptedName(name: string): boolean {
  const exts = kindInfo.value?.extensions ?? [];
  const lower = name.toLowerCase();
  return !exts.length || exts.some((e) => lower.endsWith(e.toLowerCase()));
}
onMounted(async () => {
  if (props.resumeId) {
    try {
      await load(props.resumeId);
    } catch (err) {
      error.value = erpErrorMessage(err);
    }
  }
  try {
    const info = await get<KindInfo>(`${API}/${encodeURIComponent(props.kind)}/info`);
    if (Array.isArray(info.extensions) && info.extensions.length && typeof info.formats_label === "string") kindInfo.value = info;
  } catch {
    // 讀不到時照樣可以選檔，副檔名由後端檢查
  }
});

const fields = computed<ImportField[]>(() => batch.value?.fields ?? []);
const fieldOf = (key: string): ImportField | undefined => fields.value.find((f) => f.key === key);
const fieldLabel = (key: string): string => fieldOf(key)?.label ?? "欄位";
const mapping = computed(() => batch.value?.status === "needs_mapping" || remap.value);
/** 選了「用檔案內容更新」：已存在的列這次會更新，算在可以匯入的列裡。 */
const updating = computed(() => policyShown.value && policy.value === "update");
const importable = computed(() => {
  const b = batch.value;
  if (!b) return 0;
  return b.summary.ok + b.summary.warning + (updating.value ? b.summary.existing : 0);
});
const problems = computed(() => (batch.value ? batch.value.rows.filter((r) => r.level === "error" && !r.skipped) : []));
const warnings = computed(() => (batch.value ? batch.value.rows.filter((r) => r.level === "warning" && !r.skipped) : []));
const skippedRows = computed(() => (batch.value ? batch.value.rows.filter((r) => r.skipped) : []));
const enumPending = computed(() => Object.entries(batch.value?.enum_unmapped ?? {}).filter(([, v]) => v.length > 0));
/** 後端依檔案內容產生的提醒（例如「只能防止同一份檔案重複匯入」），原樣顯示。 */
const notices = computed(() => batch.value?.notices ?? []);

function columnOf(r: Row): string | null {
  const b = batch.value;
  if (!b) return null;
  const idx = typeof r.params.column === "number" ? r.params.column : b.mapping[String(r.params.field ?? "item_key")];
  return idx !== undefined && b.headers[idx] ? b.headers[idx] : null;
}
const textOf = (r: Row): string => problemText(r.row_no, columnOf(r), r.message);
const isMissingItem = (r: Row): boolean => r.code === "item_not_found";

function adopt(b: Batch): void {
  batch.value = b;
  const p = b.params?.existing_policy;
  if (p === "skip" || p === "update") policy.value = p;
  schedulePoll();
  draft.columns = { ...b.mapping };
  draft.enums = Object.fromEntries(Object.entries(b.enum_values ?? {}).map(([k, v]) => [k, { ...v }]));
}

async function load(id: string): Promise<void> {
  adopt(await get<Batch>(`${API}/batches/${encodeURIComponent(id)}`));
}

function fail(): void {
  error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
}

// ── 選檔與上傳 ──
function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result).split(",").slice(1).join(","));
    r.onerror = () => reject(new Error("read"));
    r.readAsDataURL(file);
  });
}

async function pick(file: File | undefined): Promise<void> {
  error.value = "";
  notice.value = "";
  if (!file) return;
  if (!acceptedName(file.name)) {
    error.value = `只能匯入 ${kindInfo.value?.formats_label ?? ""}，請另存成這種格式再試一次。`;
    return;
  }
  if (file.size > MAX_BYTES) {
    error.value = "檔案太大，單一檔案最多 20 MB。";
    return;
  }
  let content: string;
  try {
    content = await readBase64(file);
  } catch {
    error.value = "讀不到這個檔案，請重新選擇。";
    return;
  }
  const res = await store.upload<{ result: string | null }>(`${API}/${encodeURIComponent(props.kind)}/upload`, { file_name: file.name, content_base64: content, params: uploadParams.value }, {}, "檔案已上傳。");
  if (res === null || !res.result) {
    fail();
    return;
  }
  remap.value = false;
  try {
    await load(res.result);
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

function onChange(e: Event): void {
  const input = e.target as HTMLInputElement;
  void pick(input.files?.[0]);
  input.value = "";
}
function onDrop(e: DragEvent): void {
  dragging.value = false;
  void pick(e.dataTransfer?.files?.[0]);
}

// ── 欄位設定 ──
function fieldAt(i: number): string {
  return Object.entries(draft.columns).find(([, idx]) => idx === i)?.[0] ?? "";
}
function setColumn(i: number, key: string): void {
  for (const [k, idx] of Object.entries(draft.columns)) if (idx === i || k === key) delete draft.columns[k];
  if (key) draft.columns[key] = i;
}
/** 已指定給列舉欄位的那一欄，在預覽列與預檢結果裡出現過的原值。 */
function enumValuesSeen(key: string): string[] {
  const b = batch.value;
  const idx = draft.columns[key];
  if (!b || idx === undefined) return [];
  const seen = new Set<string>();
  for (const r of b.preview) if ((r[idx] ?? "").trim()) seen.add(r[idx].trim());
  for (const v of b.enum_unmapped[key] ?? []) seen.add(v);
  return [...seen];
}
const enumFields = computed(() => fields.value.filter((f) => f.type === "enum" && draft.columns[f.key] !== undefined));
/** 與後端相同的正規化（NFKC、小寫、空白折疊、去掉星號），用來比對後端已存的對應。 */
const norm = (t: string): string => t.normalize("NFKC").toLowerCase().replace(/[＊*]/g, "").replace(/\s+/g, " ").trim();
function enumChoice(key: string, v: string): string {
  return draft.enums[key]?.[v] ?? batch.value?.enum_values?.[key]?.[norm(v)] ?? "";
}
function setEnum(key: string, value: string, to: string): void {
  const cur = { ...(draft.enums[key] ?? {}) };
  if (to) cur[value] = to;
  else delete cur[value];
  draft.enums[key] = cur;
}

async function saveMapping(): Promise<void> {
  const b = batch.value;
  if (!b || store.busy) return;
  error.value = "";
  const missing = fields.value.filter((f) => f.required && draft.columns[f.key] === undefined);
  if (missing.length) {
    error.value = `還有必填的欄位沒有指定：${missing.map((f) => f.label).join("、")}。請在欄位標題下方選「這一欄是…」。`;
    return;
  }
  const enumValues: Record<string, Record<string, string>> = {};
  for (const [k, v] of Object.entries(draft.enums)) if (Object.keys(v).length && draft.columns[k] !== undefined) enumValues[k] = v;
  const res = await store.run(`POST`, `${API}/batches/${encodeURIComponent(b.id)}/mapping`, { header_row: b.header_row, columns: { ...draft.columns }, enum_values: enumValues }, { localError: true });
  if (res === null) return fail();
  remap.value = false;
  await reload();
}

async function reload(): Promise<void> {
  if (!batch.value) return;
  try {
    await load(batch.value.id);
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

// ── 逐列處理 ──
async function verb(name: string, body: unknown = {}): Promise<boolean> {
  const b = batch.value;
  if (!b || store.busy) return false;
  error.value = "";
  const res = await store.run("POST", `${API}/batches/${encodeURIComponent(b.id)}/${name}`, body, { localError: true });
  if (res === null) {
    fail();
    return false;
  }
  await reload();
  return true;
}
const skip = (rows: number[], on = true): Promise<boolean> => verb("skip", { rows, skip: on });
const skipAll = (): Promise<boolean> => skip(problems.value.map((r) => r.row_no));

function openItemForm(r: Row): void {
  const value = String(r.params.key ?? r.params.value ?? "");
  itemForm.value = { row: r.row_no, prefill: props.params.key_type === "code" ? { code: value } : { barcode: value } };
}
async function itemSaved(): Promise<void> {
  itemForm.value = null;
  await verb("recheck");
}

async function applyEnums(): Promise<void> {
  const b = batch.value;
  if (!b) return;
  draft.columns = { ...b.mapping };
  await saveMapping();
}

// ── 已存在的資料 ──
async function setPolicy(value: "skip" | "update"): Promise<void> {
  const before = policy.value;
  policy.value = value;
  const b = batch.value;
  if (!b || committed.value || committing.value) return;
  if (!(await verb("params", { params: { ...props.params, existing_policy: value } }))) policy.value = before;
}

// ── 背景寫入 ──
let pollTimer: ReturnType<typeof setTimeout> | null = null;
let disposed = false;
function stopPoll(): void {
  if (pollTimer !== null) clearTimeout(pollTimer);
  pollTimer = null;
}
/** 批次寫入中時，過 `importPoll.intervalMs`（2 秒）再讀一次（讀到完成就通知頁面）。 */
function schedulePoll(): void {
  stopPoll();
  if (disposed || batch.value?.status !== "committing") return;
  pollTimer = setTimeout(() => void poll(), importPoll.intervalMs);
}
async function poll(): Promise<void> {
  pollTimer = null;
  const b = batch.value;
  if (!b || disposed) return;
  try {
    await load(b.id);
    // 讀到了就清掉之前一時讀不到的錯誤
    error.value = "";
  } catch (err) {
    error.value = erpErrorMessage(err);
    // 網路或伺服器一時讀不到就稍後再試；批次不見了（4xx）就停
    if (!staleAfter(err)) pollTimer = setTimeout(() => void poll(), importPoll.intervalMs);
    return;
  }
  if (batch.value?.status === "committed") emit("done", batch.value);
  else if (batch.value?.status === "failed") emit("failed", batch.value);
}
onBeforeUnmount(() => {
  disposed = true;
  stopPoll();
});
const committing = computed(() => batch.value?.status === "committing");
const failed = computed(() => batch.value?.status === "failed");
const failedText = computed(() => {
  const e = batch.value?.commit_error;
  const message = e?.message ?? "";
  return typeof e?.row_no === "number" ? problemText(e.row_no, null, message) : message.trim() || "背景寫入沒有成功，這批資料沒有寫入。";
});
/** 這一類資料能不能略過有問題的列（只匯入沒有問題的列）。 */
const partialAllowed = computed(() => batch.value?.allow_partial !== false);
const recheck = (): Promise<boolean> => verb("recheck");

async function downloadTemplate(): Promise<void> {
  if (!props.templateUrl) return;
  const msg = await downloadFile(props.templateUrl, props.templateName ?? "範本.xlsx");
  if (msg) error.value = msg;
}

// ── 確認 ──
async function confirm(): Promise<void> {
  const b = batch.value;
  if (!b || store.busy) return;
  error.value = "";
  notice.value = "";
  const res = await store.run("POST", `${API}/batches/${encodeURIComponent(b.id)}/confirm`, {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    if (err instanceof ApiError && (err.code === "batch_changed" || err.code === "import_unresolved")) {
      await reload();
      notice.value = err.code === "batch_changed" ? "資料在檢查之後有變動，已經重新檢查。請看一下新的結果，確定沒問題再按一次「確認匯入」。" : "還有沒處理的問題列，請先修正或略過。";
      return;
    }
    return fail();
  }
  await reload();
  if (batch.value?.status === "committed") emit("done", batch.value);
}

async function downloadProblems(): Promise<void> {
  const b = batch.value;
  if (!b) return;
  const stem = b.file_name.replace(/\.[^.]+$/, "");
  const ext = /\.xlsx$/i.test(b.file_name) ? "xlsx" : "csv";
  const msg = await downloadFile(`${API}/batches/${encodeURIComponent(b.id)}/problems`, `${stem}_問題清單.${ext}`);
  if (msg) error.value = msg;
}

const committed = computed(() => batch.value?.status === "committed");
</script>

<template>
  <div class="import-wizard" data-testid="import-wizard">
    <!-- 背景作業暫停的提示由使用匯入精靈的頁面顯示（選檔前就要看得到），這裡不再重複 -->
    <p v-if="error" class="ppage__error" role="alert" data-testid="import-error">{{ error }}</p>
    <p v-if="notice" class="erp-void" role="status" data-testid="import-notice">{{ notice }}</p>

    <section v-if="!batch" class="ppage__section" data-testid="import-pick">
      <h2 class="ppage__section-title">第 1 步：選擇檔案</h2>
      <p class="ppage__lead" data-testid="import-formats">{{ formatsText }}，單一檔案最多 20 MB。把檔案拖到這裡，或按下面的按鈕選檔。</p>
      <p v-if="templateUrl" class="ppage__actions">
        <button type="button" class="btn btn--ghost btn--sm" data-testid="import-template" @click="downloadTemplate">下載範本</button>
        <span class="ppage__meta">照範本的欄位填好再上傳，最不容易出錯。</span>
      </p>
      <fieldset v-if="policyShown" class="import-policy" data-testid="import-policy">
        <legend class="field__label">已存在的資料</legend>
        <label class="ppage__check"><input type="radio" name="import-policy" value="skip" :checked="policy === 'skip'" :disabled="store.busy" data-testid="import-policy-skip" @change="setPolicy('skip')" /> 略過（預設）</label>
        <label class="ppage__check"><input type="radio" name="import-policy" value="update" :checked="policy === 'update'" :disabled="store.busy" data-testid="import-policy-update" @change="setPolicy('update')" /> 用檔案內容更新</label>
      </fieldset>
      <div class="import-drop" :class="{ 'is-over': dragging }" data-testid="import-drop" @dragover.prevent="dragging = true" @dragleave="dragging = false" @drop.prevent="onDrop">
        <label class="btn btn--primary">
          選擇檔案
          <input type="file" :accept="accept || undefined" class="sr-only" data-testid="import-file" @change="onChange" />
        </label>
      </div>
    </section>

    <template v-else>
      <p class="ppage__meta" data-testid="import-file-name">檔案：{{ batch.file_name }}</p>
      <p v-if="batch.previous_upload" class="erp-void" role="status" data-testid="import-previous">
        這份檔案之前已經上傳過（{{ formatDate(batch.previous_upload.at) }}{{ batch.previous_upload.by_name ? `，${batch.previous_upload.by_name}` : "" }}）。如果不是要重新匯入，請不要再確認。
      </p>

      <!-- 欄位設定 -->
      <section v-if="mapping" class="ppage__section" data-testid="import-mapping">
        <h2 class="ppage__section-title">第 2 步：告訴系統每一欄是什麼</h2>
        <p class="ppage__lead">下面是檔案的前 {{ batch.preview.length }} 列。請在每個欄位標題下選「這一欄是…」，標 * 的是一定要有的。設定會記住，下次同樣格式的檔案就不用再選。</p>
        <div class="import-scroll">
          <table class="erp-lines">
            <thead>
              <tr>
                <th v-for="(h, i) in batch.headers" :key="i">
                  <span>{{ h || `第 ${i + 1} 欄` }}</span>
                  <select :value="fieldAt(i)" :aria-label="`${h || `第 ${i + 1} 欄`}這一欄是`" :data-testid="`map-col-${i}`" @change="setColumn(i, ($event.target as HTMLSelectElement).value)">
                    <option value="">這一欄是…（不使用）</option>
                    <option v-for="f in fields" :key="f.key" :value="f.key">這是{{ f.label }}{{ f.required ? " *" : "" }}</option>
                  </select>
                </th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(r, ri) in batch.preview" :key="ri">
                <td v-for="(_, ci) in batch.headers" :key="ci">{{ r[ci] ?? "" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-for="f in enumFields" :key="f.key" class="import-enum" :data-testid="`enum-${f.key}`">
          <h3>「{{ f.label }}」欄的每種寫法，各算哪一種？</h3>
          <label v-for="v in enumValuesSeen(f.key)" :key="v" class="field">
            <span class="field__label">{{ v }}</span>
            <select :value="enumChoice(f.key, v)" :data-testid="`enum-${f.key}-${v}`" @change="setEnum(f.key, v, ($event.target as HTMLSelectElement).value)">
              <option value="">還沒選</option>
              <option v-for="o in f.options ?? []" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
        </div>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="import-map-save" @click="saveMapping">檢查這份檔案</button>
          <button v-if="remap" type="button" class="btn btn--ghost" @click="remap = false">取消</button>
        </div>
      </section>

      <!-- 背景寫入中 -->
      <section v-else-if="committing" class="ppage__section" data-testid="import-committing">
        <h2 class="ppage__section-title">匯入中</h2>
        <!-- 只由這一句報讀（外層不另設 aria-live，避免同一句報讀兩次） -->
        <p class="ppage__lead" role="status">匯入中，其他同仁的存檔會稍等。完成後這裡會自動更新，可以先離開這一頁。</p>
      </section>

      <!-- 背景寫入失敗：整批沒有寫入 -->
      <section v-else-if="failed" class="ppage__section" data-testid="import-failed">
        <h2 class="ppage__section-title">這批資料沒有寫入</h2>
        <p class="erp-void" role="alert" data-testid="import-failed-message">{{ failedText }}</p>
        <p class="ppage__meta">寫入失敗時整批都不會寫入。修正資料後按「重新檢查」，確定沒問題再確認一次。</p>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="import-recheck" @click="recheck">重新檢查</button>
        </div>
      </section>

      <!-- 預檢結果 -->
      <section v-else-if="!committed" class="ppage__section" data-testid="import-review">
        <h2 class="ppage__section-title">第 3 步：檢查結果</h2>
        <p class="import-summary" data-testid="import-summary">可以匯入 {{ importable }} 列、有問題 {{ batch.summary.error }} 列</p>
        <p v-if="batch.summary.existing" class="ppage__meta" data-testid="import-existing">
          {{ updating ? `其中 ${batch.summary.existing} 列之前已經匯入過，這次會用檔案內容更新。` : `另有 ${batch.summary.existing} 列之前已經匯入過，這次會自動略過。` }}
        </p>
        <p v-if="batch.counts.skipped" class="ppage__meta">已略過 {{ batch.counts.skipped }} 列。</p>
        <p v-for="n in notices" :key="n" class="erp-void" role="status" data-testid="import-file-notice">{{ n }}</p>
        <fieldset v-if="policyShown" class="import-policy" data-testid="import-policy">
          <legend class="field__label">已存在的資料</legend>
          <label class="ppage__check"><input type="radio" name="import-policy" value="skip" :checked="policy === 'skip'" :disabled="store.busy" data-testid="import-policy-skip" @change="setPolicy('skip')" /> 略過（預設）</label>
          <label class="ppage__check"><input type="radio" name="import-policy" value="update" :checked="policy === 'update'" :disabled="store.busy" data-testid="import-policy-update" @change="setPolicy('update')" /> 用檔案內容更新</label>
        </fieldset>

        <div v-for="[key, values] in enumPending" :key="key" class="import-enum" :data-testid="`enum-pending-${key}`">
          <h3>「{{ fieldLabel(key) }}」有 {{ values.length }} 種寫法還沒設定，請選好各算哪一種</h3>
          <label v-for="v in values" :key="v" class="field">
            <span class="field__label">{{ v }}</span>
            <select :value="enumChoice(key, v)" :data-testid="`enum-${key}-${v}`" @change="setEnum(key, v, ($event.target as HTMLSelectElement).value)">
              <option value="">還沒選</option>
              <option v-for="o in fieldOf(key)?.options ?? []" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <button type="button" class="btn" :disabled="store.busy" data-testid="import-enum-apply" @click="applyEnums">套用並重新檢查</button>
        </div>

        <template v-if="problems.length">
          <h3>需要處理的列</h3>
          <ul class="ppage__list" data-testid="import-problems">
            <li v-for="r in problems.slice(0, LIST_CAP)" :key="r.row_no" class="ppage__row" :data-testid="`import-problem-${r.row_no}`">
              <span class="ppage__main">{{ textOf(r) }}</span>
              <span class="ppage__actions">
                <button v-if="isMissingItem(r)" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`import-create-item-${r.row_no}`" @click="openItemForm(r)">建立商品</button>
                <button v-if="partialAllowed" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`import-skip-${r.row_no}`" @click="skip([r.row_no])">略過這一列</button>
              </span>
            </li>
          </ul>
          <p v-if="problems.length > LIST_CAP" class="ppage__meta">還有 {{ problems.length - LIST_CAP }} 列有問題沒有列出，可以下載完整的問題清單。</p>
          <p v-if="!partialAllowed" class="ppage__meta" data-testid="import-no-partial">這一類資料不能只匯入沒有問題的列，請修正檔案後重新上傳。</p>
          <div class="ppage__actions">
            <button v-if="partialAllowed" type="button" class="btn" :disabled="store.busy" data-testid="import-skip-all" @click="skipAll">略過全部有問題的列，只匯入沒有問題的列</button>
            <button type="button" class="btn btn--ghost" data-testid="import-problems-download" @click="downloadProblems">下載問題清單</button>
          </div>
        </template>

        <section v-if="itemForm" class="ppage__section" data-testid="import-item-form">
          <h3>建立商品（第 {{ itemForm.row }} 列）</h3>
          <ItemForm :item="null" :prefill="itemForm.prefill" @saved="itemSaved" @cancel="itemForm = null" />
        </section>

        <template v-if="warnings.length">
          <h3>提醒（不影響匯入）</h3>
          <ul class="ppage__list import-warnings" data-testid="import-warnings">
            <li v-for="r in warnings.slice(0, LIST_CAP)" :key="r.row_no" class="ppage__row">{{ textOf(r) }}</li>
          </ul>
          <p v-if="warnings.length > LIST_CAP" class="ppage__meta">還有 {{ warnings.length - LIST_CAP }} 則提醒沒有列出。</p>
        </template>

        <template v-if="skippedRows.length">
          <h3>已略過的列</h3>
          <ul class="ppage__list" data-testid="import-skipped">
            <li v-for="r in skippedRows.slice(0, LIST_CAP)" :key="r.row_no" class="ppage__row">
              <span class="ppage__main">第 {{ r.row_no }} 列</span>
              <button type="button" class="btn btn--sm" :disabled="store.busy" @click="skip([r.row_no], false)">取消略過</button>
            </li>
          </ul>
        </template>

        <p v-if="background" class="ppage__meta" data-testid="import-confirm-hint">匯入期間（約 1 分鐘），其他同仁的存檔會稍等。</p>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy || batch.summary.error > 0 || importable === 0" data-testid="import-confirm" @click="confirm">確認匯入</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" data-testid="import-remap" @click="remap = true">重新設定欄位</button>
        </div>
        <p v-if="batch.summary.error > 0" class="ppage__meta" data-testid="import-confirm-blocked">還有 {{ batch.summary.error }} 列有問題，{{ partialAllowed ? "修正或略過之後" : "修正檔案後重新上傳" }}才能確認匯入。</p>
      </section>

      <section v-else class="ppage__section" data-testid="import-done">
        <h2 class="ppage__section-title">已匯入完成</h2>
        <p>這份檔案已經匯入，共 {{ batch.summary.ok + batch.summary.warning + batch.summary.existing }} 列。</p>
      </section>
    </template>
  </div>
</template>

<style scoped>
.import-drop {
  display: grid;
  place-items: center;
  padding: 32px 16px;
  border: 2px dashed var(--line);
  border-radius: var(--radius-sm);
}
.import-drop.is-over {
  border-color: var(--accent, currentColor);
}
.import-scroll {
  overflow-x: auto;
}
.import-enum {
  display: grid;
  gap: 8px;
}
.import-policy {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 16px;
  margin: 0;
  padding: 0;
  border: 0;
}
.import-policy legend {
  flex-basis: 100%;
  padding: 0;
}
/* 預檢結果在窄螢幕（390px）以卡片呈現，不左右捲動 */
.import-wizard [data-testid="import-review"] .ppage__row {
  min-width: 0;
  overflow-wrap: anywhere;
}
.import-warnings .ppage__row {
  border-left: 3px solid var(--warn, var(--line));
  padding-left: 8px;
}
@media (max-width: 759.98px) {
  .import-wizard [data-testid="import-review"] .ppage__row {
    display: grid;
    gap: 8px;
    padding: 10px 12px;
    border: 1px solid var(--line);
    border-radius: var(--radius-sm);
    margin-bottom: 8px;
  }
}
.import-summary {
  margin: 0;
  font-size: 1.1rem;
  font-weight: 600;
}
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
}
</style>
<style scoped src="../../company/prod.css"></style>
