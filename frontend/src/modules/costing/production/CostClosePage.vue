<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError, get } from "../../../api/client";
import { formatCents } from "../../../lib/twd";
import StepProgress from "../../../ui/StepProgress.vue";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { DOC_PATHS, docPath } from "../../shared/production/routes";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";

/**
 * 成本結算（月加權平均）：檢查 → 輸入工費（有製造模組才有）→ 試算預覽 → 確認結算。
 * 每一步都先說明為什麼要做；已結算的最近一個月份可以重新開啟。
 */
interface Period { yyyymm: string; status: "open" | "closed" | "not_applicable" | string; closed_at?: string | null; closed_by?: string | null }
interface Checks { drafts: Record<string, number>; negative: { item_id?: string; item_name?: string; name?: string; warehouse_name?: string; on_hand?: string }[]; preconditions: string[] }
interface PreviewItem {
  item_id: string; code?: string | null; name?: string | null;
  open_qty?: string; open_value?: number; in_valued_qty?: string; in_valued_value?: number; in_avg_qty?: string; in_avg_value?: number;
  avg_unit_cost?: string | number | null; out_qty?: string; out_value?: number; end_qty?: string; end_value?: number; warning?: string | null;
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
const drill = ref<{ item: PreviewItem; moves: Move[] } | null>(null);
const reopening = ref<string | null>(null);
const reopenError = ref("");

const hasMfg = computed(() => (store.companyView?.modules ?? []).includes("manufacturing"));
type StepKey = "check" | "labor" | "preview" | "confirm";
const stepKeys = computed<StepKey[]>(() => (hasMfg.value ? ["check", "labor", "preview", "confirm"] : ["check", "preview", "confirm"]));
const STEP_LABEL = { check: "檢查", labor: "輸入工費", preview: "試算預覽", confirm: "確認結算" } as const;
const WHY = {
  check: "為什麼先檢查：結算後這個月的單據就鎖住了，所以要先確認沒有漏過帳的草稿、也沒有庫存變成負數，算出來的成本才可靠。",
  labor: "為什麼要輸入工費：自己加工的商品，成本要把人工與製造費用算進去。",
  preview: "為什麼要試算：結算前先看每項商品算出來的平均成本，有問題可以點數字，看是哪幾張單據組成的。",
  confirm: "為什麼要確認：結算會把成本寫進每一筆出庫並鎖住這個月，之後要補單據必須先請會計重新開啟。",
} as const;
const current = computed(() => stepKeys.value.indexOf(stepKey.value));
const lastClosed = computed(() => [...periods.value].reverse().find((p) => p.status === "closed")?.yyyymm ?? null);
const firstOpen = computed(() => periods.value.find((p) => p.status === "open")?.yyyymm ?? null);
const blockers = computed(() => (checks.value ? checks.value.negative.length + checks.value.preconditions.length : 0));
const draftTotal = computed(() => Object.values(checks.value?.drafts ?? {}).reduce((n, v) => n + v, 0));
const canNext = computed(() => !!checks.value && blockers.value === 0 && (draftTotal.value === 0 || ack.value));

const monthText = (m: string): string => `${m.slice(0, 4)} 年 ${Number(m.slice(4))} 月`;
const STATUS_TEXT: Record<string, string> = { open: "還沒結算", closed: "已結算", not_applicable: "開帳前，不需結算" };
const DRAFT_NAME: Record<string, string> = {
  inv_opening: "期初開帳", inv_transfer: "調撥", inv_adjust: "庫存調整", inv_count: "盤點", pur_order: "採購單", pur_receipt: "進貨單",
  pur_return: "進貨退出", sal_quote: "報價單", sal_order: "訂單", sal_shipment: "出貨單", sal_return: "銷貨退回", rtl_store_sale: "門市銷售單",
};
const draftName = (k: string): string => DRAFT_NAME[k] ?? "其他單據";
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
  drill.value = null;
  try {
    checks.value = await get<Checks>(`${API}/${m}/checks`);
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}

async function next(): Promise<void> {
  error.value = "";
  const keys = stepKeys.value;
  const to = keys[Math.min(keys.length - 1, current.value + 1)];
  if (to === "preview" && month.value) {
    try {
      const res = await get<{ items: PreviewItem[] }>(`${API}/${month.value}/preview`);
      preview.value = res.items;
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
    const res = await get<{ moves?: Move[]; items?: Move[] }>(`${API}/${month.value}/items/${encodeURIComponent(item.item_id)}`);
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
  const res = await store.run("POST", `${API}/${m}/close`, { acknowledge_drafts: ack.value }, { localError: true });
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
      reopenError.value = `不能重新開啟${monthText(m)}：這個月份的成本已經被後續作業鎖定（例如已經用來申報或結帳）。${err.message ? `系統說明：${err.message}` : ""}`;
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
          <span class="ppage__main"><span class="ppage__name">{{ monthText(p.yyyymm) }}</span><span class="ppage__meta">{{ STATUS_TEXT[p.status] ?? "" }}</span></span>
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
            <ul class="ppage__list">
              <li v-for="(n, i) in checks.negative" :key="i" class="ppage__row">
                <span>{{ n.item_name ?? n.name }}{{ n.warehouse_name ? `（${n.warehouse_name}）` : "" }}：{{ fmtQty(n.on_hand ?? "") }}</span>
                <RouterLink :to="n.item_id ? `/erp/inventory/ledger?item_id=${encodeURIComponent(n.item_id)}` : '/erp/inventory/stock'" data-testid="negative-fix-link">去處理</RouterLink>
              </li>
            </ul>
          </div>
          <div v-if="checks.preconditions.length" data-testid="check-preconditions">
            <h3>還不能結算的原因</h3>
            <ul class="ppage__list">
              <li v-for="r in checks.preconditions" :key="r" class="ppage__row">
                <span>{{ r }}</span>
                <button v-if="r.includes('上個月份')" type="button" class="btn btn--sm" data-testid="precondition-link" @click="start(prevMonth(month!))">去結算上個月</button>
              </li>
            </ul>
          </div>
          <div v-if="draftTotal" data-testid="check-drafts">
            <h3>還有 {{ draftTotal }} 張草稿沒有過帳</h3>
            <ul class="ppage__list">
              <li v-for="(n, kind) in checks.drafts" :key="kind" class="ppage__row">
                <span>{{ draftName(String(kind)) }} {{ n }} 張</span>
                <RouterLink v-if="DOC_PATHS[String(kind)]" :to="DOC_PATHS[String(kind)]" data-testid="draft-fix-link">去處理</RouterLink>
              </li>
            </ul>
            <label class="ppage__check"><input v-model="ack" type="checkbox" data-testid="ack-drafts" /> 這些草稿日後再處理（草稿不會算進這個月的成本）</label>
          </div>
          <p v-if="!blockers && !draftTotal" class="ppage__meta" data-testid="check-ok">沒有發現問題，可以繼續。</p>
        </template>
      </template>

      <template v-else-if="stepKey === 'labor'">
        <p data-testid="labor-note">這個版本還不能輸入工費與製造費用，先以 0 計算。需要時請在製造成本功能開放後，重新開啟這個月補上。</p>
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
                <td>{{ it.warning ?? "" }}</td>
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
      </template>

      <template v-else>
        <p data-testid="confirm-text">確定要結算 {{ monthText(month) }} 嗎？共 {{ preview.length }} 項商品。結算後這個月的單據會鎖住，要補單據得先請會計重新開啟。</p>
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
