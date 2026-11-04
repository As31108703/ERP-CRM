<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { ApiError } from "../../../api/client";
import type { DocOut, EditableLine, LineColumn } from "../../../api/types";
import { formatCents, formatTwd } from "../../../lib/twd";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../PageHead.vue";
import DocList from "./DocList.vue";
import DocPage from "./DocPage.vue";
import LineEditor from "./LineEditor.vue";
import VoidPanel from "./VoidPanel.vue";
import type { ConvertSpec, DocConfig, HeaderField } from "./docConfig";
import { getDoc, matchItems } from "./docApi";
import { erpErrorMessage } from "./errors";
import { blankLine as newLine } from "./lines";
import { dollarsToMinor, fmtQty, isQty, minorToDollars } from "./qty";
import { get } from "../../../api/client";
import { useErpFlags } from "./useErpFlags";
import { useParties } from "./useParties";
import "./erp.css";

/**
 * 單據頁的共同做法：沒有 id 是清單，`new` 是新增，其餘是單據。表頭欄位、明細欄位與轉單按鈕由
 * `cfg` 描述，特別的畫面（盤點卡片、單位切換、報價提示）以 slot 補。寫入一律經 `store.run`，
 * 修改與動作帶 `If-Match-Record`；後端的錯誤訊息原樣顯示。
 */
const props = defineProps<{ cfg: DocConfig; lead?: string }>();

type Row = EditableLine & { raw?: Record<string, unknown>; [k: string]: unknown };

const blankLine = (): Row => newLine() as Row;
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
const { can } = usePermissions();
const flags = useErpFlags();
const parties = useParties();

const docId = computed(() => String(route.params.id ?? ""));
const isNew = computed(() => docId.value === "new");
const doc = ref<DocOut | null>(null);
const loadError = ref("");
const error = ref("");
const errorCode = ref("");
const warnings = ref<string[]>([]);
const form = reactive<Record<string, unknown>>({});
const lines = ref<Row[]>([blankLine()]);
const snapshot = ref("");
const voiding = ref(false);
const voidReason = ref("");
/** 使用者實際改過的欄位（`sendIfChanged` 的欄位沒改過就不送）。 */
const changed = reactive(new Set<string>());
let seq = 0;

const NEW_DOC: DocOut = {
  id: "",
  kind: props.cfg.kind,
  doc_no: "新單據",
  doc_date: "",
  status: "draft",
  row_version: 0,
  notes: null,
  lines: [],
  flow: [],
  void: { allowed: false, reason: null, alternative: null },
  next_action: null,
};
const shell = computed(() => doc.value ?? NEW_DOC);
const linesMode = computed(() => props.cfg.lines ?? "editor");
const editable = computed(() => can(props.cfg.writePermission) && (isNew.value || (doc.value !== null && (props.cfg.draftStatuses ?? ["draft"]).includes(doc.value.status))));
const showWarehouse = computed(() => flags.multiWarehouse.value);
const columns = computed<LineColumn[]>(() => props.cfg.columns);

function lineText(raw: Record<string, unknown>): string {
  const named = [raw.item_code, raw.item_name].filter((x) => typeof x === "string" && x).join(" ");
  return named || (typeof raw.description === "string" ? raw.description : "");
}

function toRows(rawLines: Record<string, unknown>[]): Row[] {
  const rows = rawLines.map((raw) => {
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
  });
  return rows.length ? rows : [blankLine()];
}

function currentSnapshot(): string {
  return JSON.stringify([form, lines.value.map(({ raw: _raw, key: _key, ...rest }) => rest)]);
}
const dirty = computed(() => snapshot.value !== currentSnapshot());

function fillForm(d: DocOut | null): void {
  for (const f of props.cfg.headerFields) {
    const v = d?.[f.key];
    changed.delete(f.key);
    form[f.key] = f.type === "checkbox" ? Boolean(v ?? f.default ?? false) : v === null || v === undefined ? (f.default ?? "") : String(v);
  }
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
    snapshot.value = currentSnapshot();
    return;
  }
  try {
    const d = await getDoc<DocOut>(props.cfg.base, docId.value);
    if (mine !== seq) return;
    doc.value = d;
    warnings.value = Array.isArray(d.warnings) ? (d.warnings as string[]) : warnings.value;
    fillForm(d);
    lines.value = toRows(d.lines);
    snapshot.value = currentSnapshot();
  } catch (err) {
    if (mine === seq) {
      doc.value = null;
      loadError.value = erpErrorMessage(err);
    }
  }
}
watch(docId, () => { warnings.value = typeof route.query.warn === "string" ? route.query.warn.split(",") : []; void load(); }, { immediate: true });

function fail(): void {
  const e = store.lastError;
  errorCode.value = e instanceof ApiError ? e.code : "";
  error.value = e ? erpErrorMessage(e) : store.error;
}

interface WriteResult { result: string | null; warnings?: string[] }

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
  if (res.warnings?.length) warnings.value = res.warnings;
  return res;
}

function headerBody(creating: boolean): Record<string, unknown> | null {
  const out: Record<string, unknown> = {};
  for (const f of props.cfg.headerFields) {
    if (creating === false && f.createOnly) continue;
    if (f.sendIfChanged && !changed.has(f.key)) continue;
    const v = form[f.key];
    if (f.type === "checkbox") out[f.key] = Boolean(v);
    else if (v === "" || v === undefined) continue;
    else if (f.type === "number") {
      if (!/^\d+(\.\d{1,2})?$/.test(String(v).trim())) {
        error.value = `「${f.label}」請輸入數字（最多兩位小數）。`;
        return null;
      }
      out[f.key] = Number(String(v).trim());
    } else out[f.key] = v;
  }
  return out;
}

/** 輸入了商品編號或條碼卻沒有選定商品的列，存檔前以完全相符比對帶入（找不到的標紅）。 */
async function resolveTyped(): Promise<boolean> {
  const loose = lines.value.filter((l) => !l.item_id && l.text.trim());
  if (!loose.length) return true;
  let hits: Awaited<ReturnType<typeof matchItems>>;
  try {
    hits = await matchItems(loose.map((l) => l.text.trim()));
  } catch (err) {
    error.value = erpErrorMessage(err);
    return false;
  }
  lines.value = lines.value.map((l) => {
    if (l.item_id || !l.text.trim()) return l;
    const hit = hits[l.text.trim()];
    if (hit && !hit.archived) return { ...l, item_id: hit.item_id, item_type: hit.item_type, tax_type: hit.tax_type, invalid: false, hint: undefined };
    return { ...l, invalid: true, hint: hit ? "這個商品已經封存" : "找不到這個編號或條碼" };
  });
  return true;
}

function lineBody(): Record<string, unknown>[] | null {
  const out: Record<string, unknown>[] = [];
  const filled = lines.value.filter((l) => l.text.trim() || l.item_id || l.qty);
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
    if (l.warehouse_id) row.warehouse_id = l.warehouse_id;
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
    if (f.required && (isNew.value || !f.createOnly) && (form[f.key] === "" || form[f.key] === undefined)) return `請先填寫「${f.label}」。`;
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
  if (linesMode.value === "editor") {
    if (!(await resolveTyped())) return false;
    const rows = lineBody();
    if (rows === null) return false;
    if (isNew.value && rows.length === 0) {
      error.value = "請至少填一列明細。";
      return false;
    }
    body = { ...body, lines: rows };
  }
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
  const warn = res.warnings?.length ? `?warn=${encodeURIComponent(res.warnings.join(","))}` : "";
  await router.push(`${spec.path}/${encodeURIComponent(res.result)}${warn}`);
}

function onAlternative(kind: string): void {
  const alt = doc.value?.void.alternative;
  if (alt?.verb) {
    void runVerb(alt.verb);
    return;
  }
  const spec = props.cfg.alternatives?.[kind];
  if (spec) void convert(spec);
}

async function confirmVoid(): Promise<void> {
  const reason = voidReason.value.trim();
  if (!reason) {
    error.value = "請寫下作廢原因。";
    return;
  }
  if (await runVerb("void", { reason })) {
    voiding.value = false;
    voidReason.value = "";
  }
}

function setLine(i: number, change: Record<string, unknown>): void {
  lines.value = lines.value.map((l, idx) => (idx === i ? { ...l, ...change } : l));
}

const secondary = computed(() => (doc.value && can(props.cfg.writePermission) ? (props.cfg.secondary?.(doc.value) ?? []).filter((a) => a.verb !== doc.value!.next_action?.verb) : []));
const WARNING_TEXT: Record<string, string> = { over_receipt: "這次進貨的數量超過採購量，仍可過帳。" };
const warningLines = computed(() => [...new Set(warnings.value.map((w) => WARNING_TEXT[w] ?? "系統提醒這張單據有需要留意的地方，請檢查內容後再繼續。"))]);
const converts = computed(() => (doc.value && can(props.cfg.writePermission) ? (props.cfg.converts?.(doc.value) ?? []) : []));
const canVoid = computed(() => doc.value !== null && doc.value.void.allowed && can(props.cfg.writePermission));

function money(n: unknown): string {
  const v = Number(n);
  return Number.isInteger(v) ? formatTwd(v) : `NT$ ${v.toFixed(2)}`;
}
const cents = (n: unknown): string => formatCents(Number(n));
const hasCost = computed(() => doc.value !== null && (doc.value.total_cost_minor !== undefined || doc.value.gross_margin_minor !== undefined));
const hasLineCost = computed(() => (doc.value?.lines ?? []).some((l) => l.cost_minor !== undefined && l.cost_minor !== null));

function partyLabel(f: HeaderField): { value: string; label: string }[] {
  if (f.type === "supplier") return parties.suppliers.value;
  if (f.type === "customer") return parties.customers.value;
  if (f.type === "warehouse") return flags.warehouses.value.map((w) => ({ value: w.id, label: w.name }));
  return f.options ?? [];
}
function fieldVisible(f: HeaderField): boolean {
  if (f.type === "warehouse" && !f.always) return flags.multiWarehouse.value;
  return true;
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
watch(() => props.cfg.headerFields, () => parties.ensure(props.cfg.headerFields.map((f) => f.type)), { immediate: true });

defineExpose({ runVerb, patchDoc, reload: load });
</script>

<template>
  <div class="ppage" :data-testid="`page-${cfg.kind}`">
    <template v-if="!docId">
      <PageHead code="DOC" :title="cfg.title" :lead="lead ?? ''">
        <RouterLink v-if="can(cfg.writePermission) && !cfg.noCreate" :to="`${cfg.path}/new`" class="btn btn--primary" data-testid="doc-create">新增{{ cfg.title }}</RouterLink>
      </PageHead>
      <section class="ppage__section">
        <DocList :base="cfg.base" :kind="cfg.kind" />
      </section>
    </template>
    <template v-else>
      <p v-if="loadError" class="ppage__error" role="alert" data-testid="doc-load-error">{{ loadError }}</p>
      <DocPage v-else-if="doc || isNew" :doc="shell" :title="cfg.title" :busy="store.busy" @action="runVerb($event)">
        <template #header>
          <slot name="header-extra" :doc="doc" :run="runVerb" :reload="load" :editable="editable" :error-code="errorCode" />
          <ul v-if="warningLines.length" class="ppage__list" data-testid="doc-warnings">
            <li v-for="w in warningLines" :key="w" class="ppage__meta">{{ w }}</li>
          </ul>
          <form class="ppage__form" novalidate data-testid="doc-form" @submit.prevent="save">
            <template v-for="f in cfg.headerFields" :key="f.key">
              <label v-if="fieldVisible(f)" class="field">
                <span class="field__label">{{ f.label }}{{ f.required ? " *" : "" }}</span>
                <input v-if="f.type === 'checkbox'" v-model="form[f.key]" type="checkbox" @change="changed.add(f.key)" :disabled="!editable || (f.createOnly && !isNew)" :data-testid="`hdr-${f.key}`" />
                <textarea v-else-if="f.type === 'textarea'" v-model="form[f.key] as string" :disabled="!editable" :data-testid="`hdr-${f.key}`" />
                <select v-else-if="f.type === 'select' || f.type === 'warehouse' || f.type === 'supplier' || f.type === 'customer'" v-model="form[f.key]" :disabled="!editable || (f.createOnly && !isNew)" :data-testid="`hdr-${f.key}`">
                  <option value="">{{ f.type === "select" ? "（請選擇）" : f.type === "warehouse" ? "（預設倉庫）" : "（請選擇）" }}</option>
                  <option v-for="o in partyLabel(f)" :key="o.value" :value="o.value">{{ o.label }}</option>
                </select>
                <input v-else v-model="form[f.key] as string" :type="f.type === 'date' ? 'date' : 'text'" :inputmode="f.type === 'number' ? 'decimal' : undefined" :disabled="!editable || (f.createOnly && !isNew)" :data-testid="`hdr-${f.key}`" />
                <span v-if="f.hint" class="field__hint">{{ f.hint }}</span>
              </label>
            </template>
          </form>
        </template>
        <template #lines>
          <slot v-if="linesMode === 'custom'" name="lines" :doc="doc" :editable="editable" :patch="patchDoc" :reload="load" :busy="store.busy" />
          <template v-else-if="linesMode === 'editor'">
            <LineEditor v-if="editable" v-model="lines" :columns="columns" :show-warehouse="showWarehouse" :show-lot="flags.hasLotItems.value" :warehouses="flags.warehouses.value" :allow-fraction="cfg.allowFraction" :allow-zero="cfg.allowZeroQty" />
            <table v-else class="erp-lines" data-testid="doc-lines">
              <thead>
                <tr>
                  <th>商品</th>
                  <th v-for="c in columns" :key="c.key">{{ c.label }}</th>
                  <th v-if="hasLineCost">成本</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(l, i) in lines" :key="l.key">
                  <td>{{ l.text }}</td>
                  <td v-for="c in columns" :key="c.key">{{ c.key === "qty" ? fmtQty(l.qty) : l[c.key] }}</td>
                  <td v-if="hasLineCost" :data-testid="`line-cost-${i}`">{{ doc!.lines[i]?.cost_minor !== undefined && doc!.lines[i]?.cost_minor !== null ? cents(doc!.lines[i].cost_minor) : "" }}</td>
                </tr>
              </tbody>
            </table>
            <slot name="after-lines" :doc="doc" :form="form" :lines="lines" :set-line="setLine" :editable="editable" />
          </template>
          <p v-if="doc && doc.total !== undefined && doc.total !== null" class="ppage__meta" data-testid="doc-total">
            <template v-if="doc.net !== undefined">未稅 {{ money(doc.net) }}　稅額 {{ money(doc.tax) }}　</template>合計 {{ money(doc.total) }}
          </p>
          <p v-if="hasCost && doc!.total_cost_minor !== undefined" class="ppage__meta" data-testid="doc-cost">成本 {{ cents(doc!.total_cost_minor) }}</p>
          <p v-if="hasCost && doc!.gross_margin_minor !== undefined" class="ppage__meta" data-testid="doc-margin">毛利 {{ cents(doc!.gross_margin_minor) }}</p>
          <p v-if="error" class="ppage__error" role="alert" data-testid="doc-error">{{ error }}</p>
          <slot name="actions" :doc="doc" :run="runVerb" :error-code="errorCode" :busy="store.busy" />
          <div class="ppage__actions">
            <button v-if="editable && (linesMode !== 'custom' || isNew)" type="button" class="btn" :disabled="store.busy" data-testid="doc-save" @click="save">儲存</button>
            <button v-for="a in secondary" :key="a.verb" type="button" class="btn" :disabled="store.busy" :data-testid="`verb-${a.verb}`" @click="runVerb(a.verb)">{{ a.label }}</button>
            <button v-for="c in converts" :key="c.key" type="button" class="btn" :disabled="store.busy" :data-testid="`convert-${c.key}`" @click="convert(c)">{{ c.label }}</button>
            <button v-if="canVoid && !voiding" type="button" class="btn btn--ghost" data-testid="doc-void" @click="voiding = true">作廢</button>
          </div>
          <div v-if="voiding" class="erp-void" data-testid="void-form">
            <label class="field">
              <span class="field__label">作廢原因 *</span>
              <input v-model="voidReason" type="text" maxlength="200" data-testid="void-reason" />
            </label>
            <div class="ppage__actions">
              <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="void-confirm" @click="confirmVoid">確定作廢</button>
              <button type="button" class="btn btn--ghost" @click="voiding = false">取消</button>
            </div>
          </div>
          <VoidPanel v-if="doc" :void="doc.void" @alternative="onAlternative" />
        </template>
      </DocPage>
      <p v-else class="ppage__meta">讀取中…</p>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
