<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError, get } from "../../../api/client";
import type { CostAllocation, CostChecksManufacturing, WoCostRow } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import StepProgress from "../../../ui/StepProgress.vue";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { dollarsToMinor, fmtQty, minorToDollars } from "../../shared/production/qty";
import { DOC_PATHS, docPath } from "../../shared/production/routes";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import ConversionCostStep from "./ConversionCostStep.vue";
import WorkOrderCostTable from "./WorkOrderCostTable.vue";

/**
 * 成本結算（月加權平均）：檢查 → 輸入工費（有製造模組才有）→ 試算預覽 → 確認結算。
 * 每一步都先說明為什麼要做；已結算的最近一個月份可以重新開啟。
 */
interface Period { yyyymm: string; status: "open" | "closed" | "not_applicable" | string; status_label?: string | null; closed_at?: string | null; closed_by?: string | null }
interface Checks {
  drafts: { doc_kind: string; label: string; count: number }[];
  negative: { item_id?: string; item_name?: string; name?: string; warehouse_name?: string; on_hand?: string }[];
  preconditions: { code: string; message: string }[];
  /** 製造模組的檢查；沒有啟用製造的公司沒有這個鍵或 `enabled` 為 false。 */
  manufacturing?: CostChecksManufacturing;
}
interface PreviewItem {
  item_id: string; code?: string | null; name?: string | null;
  open_qty?: string; open_value?: number; in_valued_qty?: string; in_valued_value?: number; in_avg_qty?: string; in_avg_value?: number;
  avg_unit_cost?: string | number | null; out_qty?: string; out_value?: number; end_qty?: string; end_value?: number; warning?: { code?: string; label?: string | null } | null;
}
interface Move { doc_kind?: string | null; doc_id?: string | null; doc_no?: string | null; doc_date?: string; move_kind?: string; qty?: string; value_minor?: number | null; label?: string }

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/costing/periods";

const periods = ref<Period[]>([]);
const loadError = ref("");
const error = ref("");
const done = ref("");
const month = ref<string | null>(null);
const stepKey = ref<"check" | "labor" | "preview" | "confirm">("check");
const checks = ref<Checks | null>(null);
const ack = ref(false);
const preview = ref<PreviewItem[]>([]);
const woCosts = ref<WoCostRow[]>([]);
const allocation = ref<CostAllocation | null>(null);
/** 第 2 步輸入的工費（元，字串）；送出時換成分。 */
const labor = ref("");
const overhead = ref("");
const laborError = ref("");
const drill = ref<{ item: PreviewItem; moves: Move[] } | null>(null);
const reopening = ref<string | null>(null);
const reopenError = ref("");

const mfg = computed(() => (checks.value?.manufacturing?.enabled ? checks.value.manufacturing : null));
const hasMfg = computed(() => mfg.value !== null);
type StepKey = "check" | "labor" | "preview" | "confirm";
const stepKeys = computed<StepKey[]>(() => (hasMfg.value ? ["check", "labor", "preview", "confirm"] : ["check", "preview", "confirm"]));
const STEP_LABEL = { check: "檢查", labor: "輸入工費", preview: "試算預覽", confirm: "確認結算" } as const;
const WHY = {
  check: "為什麼先檢查：結算後這個月的單據就鎖住了，所以要先確認沒有漏過帳的草稿、也沒有庫存變成負數，算出來的成本才可靠。",
  labor: "為什麼要輸入工費：自己加工的商品，成本要把人工與製造費用算進去，再分攤到這個月的工單。",
  preview: "為什麼要試算：結算前先看每項商品算出來的平均成本，有問題可以點數字，看是哪幾張單據組成的。",
  confirm: "為什麼要確認：結算會把成本寫進每一筆出庫並鎖住這個月，之後要補單據必須先請會計重新開啟。",
} as const;
const current = computed(() => stepKeys.value.indexOf(stepKey.value));
const lastClosed = computed(() => [...periods.value].reverse().find((p) => p.status === "closed")?.yyyymm ?? null);
const firstOpen = computed(() => periods.value.find((p) => p.status === "open")?.yyyymm ?? null);
const feeMissing = computed(() => mfg.value?.subcontract_fee_missing ?? []);
/** 委外加工費的前置條件另有可點的清單，不在「還不能結算的原因」重複一次。 */
const preconditions = computed(() => (checks.value?.preconditions ?? []).filter((r) => !(feeMissing.value.length && r.code === "subcontract_fee_filled")));
const blockers = computed(() => (checks.value ? checks.value.negative.length + preconditions.value.length + feeMissing.value.length : 0));
const draftTotal = computed(() => (checks.value?.drafts ?? []).reduce((n, d) => n + d.count, 0));
const canNext = computed(() => !!checks.value && blockers.value === 0 && (draftTotal.value === 0 || ack.value));

const monthText = (m: string): string => `${m.slice(0, 4)} 年 ${Number(m.slice(4))} 月`;
const cents = (n: unknown): string => (typeof n === "number" ? formatCents(n) : "");
function avg(v: string | number | null | undefined): string {
  if (v === null || v === undefined || v === "") return "";
  const n = Number(v);
  return Number.isNaN(n) ? "" : Number.isInteger(n) ? formatCents(n) : `NT$ ${(n / 100).toFixed(4).replace(/0+$/, "")}`;
}
const prevMonth = (m: string): string => `${Number(m.slice(4)) === 1 ? Number(m.slice(0, 4)) - 1 : m.slice(0, 4)}${String(Number(m.slice(4)) === 1 ? 12 : Number(m.slice(4)) - 1).padStart(2, "0")}`;

async function loadPeriods(): Promise<void> {
  loadError.value = "";
  try {
    const res = await get<Period[] | { items: Period[] }>(API);
    periods.value = Array.isArray(res) ? res : res.items;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

async function start(m: string): Promise<void> {
  error.value = "";
  done.value = "";
  month.value = m;
  stepKey.value = "check";
  ack.value = false;
  checks.value = null;
  preview.value = [];
  woCosts.value = [];
  allocation.value = null;
  drill.value = null;
  labor.value = "";
  overhead.value = "";
  laborError.value = "";
  try {
    checks.value = await get<Checks>(`${API}/${m}/checks`);
    const d = checks.value.manufacturing?.conversion_defaults;
    if (d) {
      labor.value = minorToDollars(d.labor_minor) || "0";
      overhead.value = minorToDollars(d.overhead_minor) || "0";
    }
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

/** 製造公司的工費（分）；格式不對時回傳錯誤訊息。沒有製造模組時回傳空物件（不送）。 */
function conversion(): Record<string, number> | string {
  if (!hasMfg.value) return {};
  const l = dollarsToMinor(labor.value);
  const o = dollarsToMinor(overhead.value);
  if (l === null) return "直接人工請填 0 以上的金額（元，最多兩位小數）；沒有就填 0。";
  if (o === null) return "製造費用請填 0 以上的金額（元，最多兩位小數）；沒有就填 0。";
  return { labor_minor: l, overhead_minor: o };
}

/** 試算與鑽取的查詢字串：未結算月份的工單成本隨工費改變，鑽取要帶同樣的工費。 */
function conversionQuery(conv: Record<string, number>): string {
  return new URLSearchParams(Object.entries(conv).map(([k, v]) => [k, String(v)])).toString();
}
const drillQuery = computed(() => {
  const conv = conversion();
  return typeof conv === "string" ? "" : conversionQuery(conv);
});

async function next(): Promise<void> {
  error.value = "";
  const keys = stepKeys.value;
  const to = keys[Math.min(keys.length - 1, current.value + 1)];
  if (to === "preview" && month.value) {
    const conv = conversion();
    if (typeof conv === "string") {
      laborError.value = conv;
      return;
    }
    laborError.value = "";
    const qs = conversionQuery(conv);
    try {
      const res = await get<{ items: PreviewItem[]; work_orders?: WoCostRow[]; allocation?: CostAllocation | null }>(`${API}/${month.value}/preview${qs ? `?${qs}` : ""}`);
      preview.value = res.items;
      woCosts.value = res.work_orders ?? [];
      allocation.value = res.allocation ?? null;
    } catch (err) {
      error.value = erpErrorMessage(err);
      return;
    }
  }
  stepKey.value = to;
}
function back(): void {
  const keys = stepKeys.value;
  stepKey.value = keys[Math.max(0, current.value - 1)];
}

async function open(item: PreviewItem): Promise<void> {
  if (!month.value) return;
  if (drill.value?.item.item_id === item.item_id) {
    drill.value = null;
    return;
  }
  try {
    const qs = drillQuery.value;
    const res = await get<{ moves?: Move[]; items?: Move[] }>(`${API}/${month.value}/items/${encodeURIComponent(item.item_id)}${qs ? `?${qs}` : ""}`);
    drill.value = { item, moves: res.moves ?? res.items ?? [] };
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

function reasonsOf(err: unknown): string[] {
  const r = err instanceof ApiError ? err.detail?.reasons : null;
  return Array.isArray(r) ? r.map(String) : [];
}

async function close(): Promise<void> {
  const m = month.value;
  if (!m || store.busy) return;
  error.value = "";
  const conv = conversion();
  if (typeof conv === "string") {
    error.value = conv;
    return;
  }
  const res = await store.run("POST", `${API}/${m}/close`, { acknowledge_drafts: ack.value, ...conv }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    const reasons = reasonsOf(err);
    error.value = reasons.length ? `還不能結算：${reasons.join("；")}` : err ? erpErrorMessage(err) : store.error;
    return;
  }
  done.value = `${monthText(m)}的成本已經結算。`;
  month.value = null;
  await loadPeriods();
}

async function reopen(m: string): Promise<void> {
  if (store.busy) return;
  reopenError.value = "";
  const res = await store.run("POST", `${API}/${m}/reopen`, {}, { localError: true });
  if (res === null) {
    const err = store.lastError;
    if (err instanceof ApiError && err.code === "period_locked") {
      reopenError.value = `不能重新開啟${monthText(m)}：這個月份已被鎖定。${err.message ? `原因：${err.message}` : ""}`;
    } else if (err instanceof ApiError && err.code === "period_not_ready") {
      reopenError.value = reasonsOf(err).join("；") || "只能重新開啟最近一個已結算的月份。";
    } else {
      reopenError.value = err ? erpErrorMessage(err) : store.error;
    }
    return;
  }
  reopening.value = null;
  done.value = `${monthText(m)}已重新開啟，可以補單據後再結算。`;
  await loadPeriods();
}

onMounted(() => void loadPeriods());
</script>

<template>
  <div class="ppage" data-testid="page-cost-close">
    <PageHead code="CST" title="成本結算" lead="每個月結一次，把進貨成本平均後算進出貨的成本，才看得到真正的毛利。" />
    <WorkerBanner />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="done" class="erp-void" role="status" data-testid="cost-done">{{ done }}</p>

    <section v-if="!month" class="ppage__section">
      <h2 class="ppage__section-title">月份</h2>
      <p v-if="!periods.length && !loadError" class="ppage__empty">還沒有可以結算的月份。請先完成期初開帳。</p>
      <ul class="ppage__list">
        <li v-for="p in periods" :key="p.yyyymm" class="ppage__row" data-testid="period-row">
          <span class="ppage__main"><span class="ppage__name">{{ monthText(p.yyyymm) }}</span><span class="ppage__meta">{{ p.status_label ?? "" }}</span></span>
          <span class="ppage__actions">
            <button v-if="p.status === 'open' && can('cost:close') && p.yyyymm === firstOpen" type="button" class="btn btn--primary" :data-testid="`start-${p.yyyymm}`" @click="start(p.yyyymm)">結算這個月</button>
            <span v-else-if="p.status === 'open' && p.yyyymm !== firstOpen" class="ppage__meta">要先結算前面的月份</span>
            <template v-if="p.status === 'closed' && can('cost:close') && p.yyyymm === lastClosed">
              <button v-if="reopening !== p.yyyymm" type="button" class="btn btn--sm" :data-testid="`reopen-${p.yyyymm}`" @click="((reopening = p.yyyymm), (reopenError = ''))">重新開啟</button>
              <template v-else>
                <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" data-testid="reopen-confirm" @click="reopen(p.yyyymm)">確定重新開啟</button>
                <button type="button" class="btn btn--sm btn--ghost" @click="reopening = null">取消</button>
              </template>
            </template>
          </span>
          <p v-if="reopening === p.yyyymm" class="ppage__meta" style="flex-basis: 100%">重新開啟後，這個月的成本會清空，可以補單據再重新結算。</p>
        </li>
      </ul>
      <p v-if="reopenError" class="ppage__error" role="alert" data-testid="reopen-error">{{ reopenError }}</p>
    </section>

    <section v-else class="ppage__section" data-testid="cost-wizard">
      <h2 class="ppage__section-title">結算 {{ monthText(month) }}</h2>
      <StepProgress label="成本結算步驟" :steps="stepKeys.map((k) => STEP_LABEL[k])" :current="current" />
      <p class="ppage__lead" data-testid="step-why">{{ WHY[stepKey] }}</p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="cost-error">{{ error }}</p>

      <template v-if="stepKey === 'check'">
        <p v-if="!checks" class="ppage__meta">檢查中…</p>
        <template v-else>
          <div v-if="checks.negative.length" data-testid="check-negative">
            <h3>有商品庫存是負的</h3>
            <p class="ppage__meta">負庫存會讓平均成本算不準，請先補進貨或做庫存調整。</p>
            <p class="ppage__meta" data-testid="check-negative-backdated">如果是補登了較早日期的出庫（出貨、進貨退出或調整），可能讓那個月底的庫存變成負數，那個月就不能結算（過帳時系統會提醒「月底庫存為負」）。處理方式：作廢那張出庫單據，或把對應的進貨補登到更早的日期，再回來結算。</p>
            <ul class="ppage__list">
              <li v-for="(n, i) in checks.negative" :key="i" class="ppage__row">
                <span>{{ n.item_name ?? n.name }}{{ n.warehouse_name ? `（${n.warehouse_name}）` : "" }}：{{ fmtQty(n.on_hand ?? "") }}</span>
                <RouterLink :to="n.item_id ? `/erp/inventory/ledger?item_id=${encodeURIComponent(n.item_id)}` : '/erp/inventory/stock'" data-testid="negative-fix-link">去處理</RouterLink>
              </li>
            </ul>
          </div>
          <div v-if="preconditions.length" data-testid="check-preconditions">
            <h3>還不能結算的原因</h3>
            <ul class="ppage__list">
              <li v-for="r in preconditions" :key="r.code + r.message" class="ppage__row">
                <span>{{ r.message }}</span>
                <button v-if="r.code === 'prior_month_open'" type="button" class="btn btn--sm" data-testid="precondition-link" @click="start(prevMonth(month!))">去結算上個月</button>
              </li>
            </ul>
          </div>
          <div v-if="feeMissing.length" data-testid="check-fee-missing">
            <h3>還沒填加工費的委外完工入庫</h3>
            <p class="ppage__meta">委外加工費是成品成本的一部分，要先補填才能結算。</p>
            <ul class="ppage__list">
              <li v-for="f in feeMissing" :key="f.fg_receipt_id" class="ppage__row">
                <span>{{ f.doc_no }}<template v-if="f.work_order_no">（工單 {{ f.work_order_no }}）</template></span>
                <RouterLink :to="docPath('mfg_fg_receipt', f.fg_receipt_id) ?? ''" data-testid="fee-fix-link">去填加工費</RouterLink>
              </li>
            </ul>
          </div>
          <div v-if="mfg?.wip_open.length" data-testid="check-wip-open">
            <h3>未完工但已領料的工單</h3>
            <p class="ppage__meta">只是提醒：這些工單的成本會留在在製品，下個月完工時再轉出，不影響這個月結算。</p>
            <ul class="ppage__list">
              <li v-for="w in mfg.wip_open" :key="w.work_order_id" class="ppage__row">
                <RouterLink v-if="docPath('mfg_work_order', w.work_order_id)" :to="docPath('mfg_work_order', w.work_order_id)!">{{ w.doc_no }}</RouterLink>
                <span class="ppage__meta">{{ w.item_name ?? "" }}</span>
              </li>
            </ul>
          </div>
          <div v-if="draftTotal" data-testid="check-drafts">
            <h3>還有 {{ draftTotal }} 張草稿沒有過帳</h3>
            <ul class="ppage__list">
              <li v-for="d in checks.drafts" :key="d.doc_kind" class="ppage__row">
                <span>{{ d.label }} {{ d.count }} 張</span>
                <RouterLink v-if="DOC_PATHS[d.doc_kind]" :to="DOC_PATHS[d.doc_kind]" data-testid="draft-fix-link">去處理</RouterLink>
              </li>
            </ul>
            <label class="ppage__check"><input v-model="ack" type="checkbox" data-testid="ack-drafts" /> 這些草稿日後再處理（草稿不會算進這個月的成本）</label>
          </div>
          <p v-if="!blockers && !draftTotal" class="ppage__meta" data-testid="check-ok">沒有發現問題，可以繼續。</p>
        </template>
      </template>

      <template v-else-if="stepKey === 'labor'">
        <ConversionCostStep v-model:labor="labor" v-model:overhead="overhead" :month="month" :defaults="mfg?.conversion_defaults ?? null" :error="laborError" />
      </template>

      <template v-else-if="stepKey === 'preview'">
        <p v-if="!preview.length" class="ppage__empty">這個月沒有商品進出。</p>
        <div v-else class="cost-scroll">
          <table class="erp-lines" data-testid="preview-table">
            <thead><tr><th>商品</th><th>期初</th><th>進貨</th><th>平均成本</th><th>出庫</th><th>期末</th><th>提醒</th></tr></thead>
            <tbody>
              <tr v-for="it in preview" :key="it.item_id" :data-testid="`preview-row-${it.item_id}`">
                <td>{{ it.code }} {{ it.name }}</td>
                <td><button type="button" class="btn btn--sm btn--ghost" :data-testid="`drill-open-${it.item_id}`" @click="open(it)">{{ fmtQty(it.open_qty ?? "0") }} / {{ cents(it.open_value) }}</button></td>
                <td><button type="button" class="btn btn--sm btn--ghost" @click="open(it)">{{ fmtQty(it.in_valued_qty ?? "0") }} / {{ cents(it.in_valued_value) }}</button></td>
                <td><button type="button" class="btn btn--sm btn--ghost" @click="open(it)">{{ avg(it.avg_unit_cost) }}</button></td>
                <td><button type="button" class="btn btn--sm btn--ghost" @click="open(it)">{{ fmtQty(it.out_qty ?? "0") }} / {{ cents(it.out_value) }}</button></td>
                <td><button type="button" class="btn btn--sm btn--ghost" @click="open(it)">{{ fmtQty(it.end_qty ?? "0") }} / {{ cents(it.end_value) }}</button></td>
                <td data-testid="preview-warning">{{ it.warning?.label ?? "" }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="drill" class="erp-void" data-testid="drilldown">
          <h3>{{ drill.item.name }}　這個月的進出</h3>
          <p v-if="!drill.moves.length" class="ppage__empty">沒有進出紀錄。</p>
          <ul class="ppage__list">
            <li v-for="(m, i) in drill.moves" :key="i" class="ppage__row" data-testid="drill-move">
              <RouterLink v-if="m.doc_kind && m.doc_id && docPath(m.doc_kind, m.doc_id)" :to="docPath(m.doc_kind, m.doc_id)!" data-testid="drill-doc">{{ m.doc_no }}</RouterLink>
              <span v-else>{{ m.doc_no ?? m.label ?? "" }}</span>
              <span class="ppage__meta">{{ m.doc_date }} {{ m.qty ? fmtQty(m.qty) : "" }} {{ m.value_minor !== undefined && m.value_minor !== null ? cents(m.value_minor) : "" }}</span>
            </li>
          </ul>
        </div>
        <WorkOrderCostTable v-if="hasMfg" :rows="woCosts" :allocation="allocation" :month="month" :query="drillQuery" />
      </template>

      <template v-else>
        <p data-testid="confirm-text">確定要結算 {{ monthText(month) }} 嗎？共 {{ preview.length }} 項商品<template v-if="hasMfg">，直接人工 {{ labor }} 元、製造費用 {{ overhead }} 元</template>。結算後這個月的單據會鎖住，要補單據得先請會計重新開啟。</p>
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="cost-confirm" @click="close">確認結算</button>
      </template>

      <div class="ppage__actions">
        <button v-if="current > 0" type="button" class="btn btn--ghost" data-testid="cost-back" @click="back">上一步</button>
        <button v-if="stepKey !== 'confirm'" type="button" class="btn btn--primary" :disabled="stepKey === 'check' && !canNext" data-testid="cost-next" @click="next">下一步</button>
        <button type="button" class="btn btn--ghost" @click="month = null">離開</button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.cost-scroll {
  overflow-x: auto;
}
</style>
<style scoped src="../../company/prod.css"></style>
