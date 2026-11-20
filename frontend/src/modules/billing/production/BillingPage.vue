<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { ApiError } from "../../../api/client";
import type { BillingBill, BillingPlan, BillingView } from "../../../api/types";
import { downloadFile } from "../../../lib/download";
import { useWriteGuard } from "../../../lib/writeGuard";
import { useWorkspaceStore } from "../../../stores/workspace";
import ProgressBar from "../../../ui/ProgressBar.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import PageHead from "../../shared/PageHead.vue";
import { BILLING_API, dayText, fetchBilling, fetchBills, money, planPrice, seatPrice } from "./billingApi";
import CancelDialog from "./CancelDialog.vue";
import ExportPanel from "./ExportPanel.vue";

/**
 * 方案與帳單（`/company/billing`，`billing:manage`，只有老闆，雲端版）：
 * - 目前方案、狀態與到期日，用量條（筆數與人數）；
 * - 選擇方案（方案、月繳／年繳、加購人數）→ `billing.choose_plan`（有待付款帳單時後端回 409 `bill_open`，
 *   人數不夠時 409 `plan_seats_below_usage`，訊息照登）；
 * - 帳單清單與電子發票證明聯下載；
 * - 停止訂閱（`CancelDialog` 兩段確認）與恢復訂閱；
 * - 完整資料匯出包。
 * 這一頁在唯讀期間仍可操作（preflight R-30 允許清單）。狀態、週期、模組名稱與說明都照登後端。
 */
const store = useWorkspaceStore();
const guard = useWriteGuard({ allowedWhenReadOnly: true });

const view = shallowRef<BillingView | null>(null);
const bills = ref<BillingBill[]>([]);
const loadError = ref("");
const billsError = ref("");
const notOpen = ref(false);

async function load(): Promise<void> {
  loadError.value = "";
  billsError.value = "";
  const [v, b] = await Promise.allSettled([fetchBilling(), fetchBills()]);
  // 訂閱還沒啟用（後端沒有掛上 /api/v1/billing）：說明尚未開放，匯出包照常可用
  const closed = (r: PromiseSettledResult<unknown>) => r.status === "rejected" && r.reason instanceof ApiError && r.reason.status === 404;
  notOpen.value = closed(v);
  if (v.status === "fulfilled") view.value = v.value;
  else if (!notOpen.value) loadError.value = erpErrorMessage(v.reason);
  if (b.status === "fulfilled") bills.value = Array.isArray(b.value) ? b.value : [];
  else if (!closed(b)) billsError.value = erpErrorMessage(b.reason);
}
onMounted(load);

const sub = computed(() => view.value?.subscription ?? null);
const plan = computed(() => view.value?.plan ?? null);
const cycles = computed(() => view.value?.cycles ?? []);

/** 目前這一期（或試用）到哪一天。 */
const until = computed(() => {
  const s = sub.value;
  if (!s) return null;
  if (s.status === "trialing") return { label: "試用到", value: s.trial_ends_at };
  if (s.status === "cancelled" || s.status === "read_only") return s.purge_after ? { label: "資料保留到", value: s.purge_after } : null;
  return s.current_period_end ? { label: "這一期到", value: s.current_period_end } : null;
});
const pendingPlanName = computed(() => {
  const code = sub.value?.pending_plan_code;
  if (!code) return null;
  return view.value?.plans.find((p) => p.code === code)?.name ?? code;
});
const pendingCycleLabel = computed(() => cycles.value.find((c) => c.value === sub.value?.pending_cycle)?.label ?? "");
const cancelRequested = computed(() => Boolean(sub.value?.cancel_requested_at));
const canResume = computed(() => cancelRequested.value || sub.value?.status === "cancelled");
const canCancel = computed(() => {
  const s = sub.value;
  return Boolean(s) && !cancelRequested.value && ["trialing", "active", "past_due", "read_only"].includes(s?.status ?? "");
});

/* ── 選擇方案 ─────────────────────────── */
const choice = ref("");
const cycle = ref("");
const extraSeats = ref(0);
const chooseError = ref("");
const chooseDone = ref("");
watch(view, (v) => {
  if (!v) return;
  const current = v.subscription;
  if (!choice.value) choice.value = v.plans.some((p) => p.code === current?.plan_code) ? current!.plan_code : (v.plans[0]?.code ?? "");
  if (!cycle.value) cycle.value = current && (v.cycles ?? []).some((c) => c.value === current.cycle) ? current.cycle : (v.cycles?.[0]?.value ?? "");
  if (current && current.plan_code === choice.value) extraSeats.value = current.extra_seats;
});
const chosen = computed<BillingPlan | null>(() => view.value?.plans.find((p) => p.code === choice.value) ?? null);
const seatsValid = computed(() => Number.isInteger(extraSeats.value) && extraSeats.value >= 0);
const estimate = computed(() => {
  const p = chosen.value;
  if (!p || !cycle.value || !seatsValid.value) return null;
  return planPrice(p, cycle.value) + seatPrice(p, cycle.value) * extraSeats.value;
});
const cycleLabel = computed(() => cycles.value.find((c) => c.value === cycle.value)?.label ?? "");

async function choosePlan(): Promise<void> {
  if (!chosen.value || !cycle.value || !seatsValid.value || store.busy || guard.disabled.value) return;
  chooseError.value = "";
  chooseDone.value = "";
  const res = await store.run(
    "POST",
    BILLING_API.choosePlan,
    { plan_code: chosen.value.code, cycle: cycle.value, extra_seats: extraSeats.value },
    { localError: true },
  );
  if (res === null) {
    chooseError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  } else {
    chooseDone.value = "已送出。付款完成後就會換成新的方案，帳單會出現在下方。";
  }
  await load();
}

/* ── 停止與恢復訂閱 ─────────────────────────── */
const cancelOpen = ref(false);
const actionError = ref("");
const actionDone = ref("");
async function onCancelled(): Promise<void> {
  cancelOpen.value = false;
  actionDone.value = "已申請停止訂閱。";
  await load();
}
async function resume(): Promise<void> {
  if (store.busy || guard.disabled.value) return;
  actionError.value = "";
  actionDone.value = "";
  const res = await store.run("POST", BILLING_API.resume, {}, { localError: true });
  if (res === null) actionError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
  else actionDone.value = "已恢復訂閱。";
  await load();
}

/* ── 帳單 ─────────────────────────── */
const downloading = ref<string | null>(null);
async function downloadInvoice(bill: BillingBill): Promise<void> {
  if (downloading.value) return;
  downloading.value = bill.id;
  billsError.value = "";
  try {
    const failed = await downloadFile(BILLING_API.invoice(bill.id), `${bill.einvoice_no ?? "invoice"}.pdf`);
    if (failed) billsError.value = failed;
  } finally {
    downloading.value = null;
  }
}

function usageTone(count: number, limit: number | null): "accent" | "warn" | "danger" {
  if (!limit) return "accent";
  if (count >= limit) return "danger";
  return count * 100 >= limit * 80 ? "warn" : "accent";
}
function limitText(limit: number | null): string {
  return limit === null ? "不限" : String(limit);
}
</script>

<template>
  <div class="ppage" data-testid="page-billing">
    <PageHead code="COMPANY · BILLING" title="方案與帳單" lead="查看目前的方案與用量、選擇方案、下載帳單的電子發票，或申請完整資料匯出包。" />
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="billing-load-error">{{ loadError }}</p>
    <p v-if="notOpen" class="ppage__empty" role="status" data-testid="billing-not-open">方案與帳單尚未開放。</p>
    <p v-if="guard.reason.value" class="ppage__error" role="alert">{{ guard.reason.value }}</p>

    <section v-if="view" class="ppage__section" data-testid="billing-current">
      <div class="ppage__section-head">
        <h2 class="ppage__section-title">目前方案</h2>
        <span v-if="sub" class="badge" data-testid="billing-status">{{ sub.status_label ?? sub.status }}</span>
      </div>
      <p v-if="!sub" class="ppage__empty">這家公司沒有訂閱資料。</p>
      <dl v-else class="bill__facts">
        <div>
          <dt>方案</dt>
          <dd data-testid="billing-plan">{{ plan?.name ?? sub.plan_code }}<template v-if="sub.cycle_label">（{{ sub.cycle_label }}）</template></dd>
        </div>
        <div v-if="until">
          <dt>{{ until.label }}</dt>
          <dd data-testid="billing-until">{{ dayText(until.value) }}</dd>
        </div>
        <div>
          <dt>加購人數</dt>
          <dd class="num">{{ sub.extra_seats }}</dd>
        </div>
        <div v-if="pendingPlanName">
          <dt>下一期</dt>
          <dd data-testid="billing-pending">{{ pendingPlanName }}<template v-if="pendingCycleLabel">（{{ pendingCycleLabel }}）</template></dd>
        </div>
      </dl>
      <p v-if="cancelRequested && sub" class="ppage__lead" data-testid="billing-cancel-requested">
        已在 {{ dayText(sub.cancel_requested_at) }} 申請停止訂閱。
      </p>
      <p v-if="actionError" class="ppage__error" role="alert" data-testid="billing-action-error">{{ actionError }}</p>
      <p v-if="actionDone" class="ppage__ok" role="status">{{ actionDone }}</p>
      <div v-if="sub" class="ppage__actions">
        <button
          v-if="canResume"
          type="button"
          class="btn btn--primary btn--sm"
          :disabled="store.busy || guard.disabled.value"
          data-testid="billing-resume"
          @click="resume"
        >
          恢復訂閱
        </button>
        <button
          v-if="canCancel"
          type="button"
          class="btn btn--ghost btn--sm"
          :disabled="guard.disabled.value"
          data-testid="billing-cancel"
          @click="cancelOpen = true"
        >
          停止訂閱
        </button>
      </div>
    </section>

    <section v-if="view" class="ppage__section" data-testid="billing-usage">
      <h2 class="ppage__section-title">用量</h2>
      <div class="bill__usage">
        <div class="bill__meter" data-testid="usage-seats">
          <ProgressBar
            v-if="view.seats.limit !== null"
            :label="`人數 ${view.seats.used}／${view.seats.limit}`"
            :value="view.seats.used"
            :max="view.seats.limit"
            :tone="usageTone(view.seats.used, view.seats.limit)"
          />
          <p v-else class="ppage__meta">人數 {{ view.seats.used }}（不限）</p>
        </div>
        <div v-for="u in view.usage" :key="u.collection" class="bill__meter" :data-testid="`usage-${u.collection}`">
          <ProgressBar v-if="u.limit !== null" :label="`${u.label} ${u.count}／${u.limit} 筆`" :value="u.count" :max="u.limit" :tone="usageTone(u.count, u.limit)" />
          <p v-else class="ppage__meta">{{ u.label }} {{ u.count }} 筆（不限）</p>
        </div>
      </div>
    </section>

    <section v-if="view" class="ppage__section" data-testid="billing-choose">
      <h2 class="ppage__section-title">選擇方案</h2>
      <p class="ppage__lead">選好之後會開立帳單，付款完成就換成新的方案。</p>
      <fieldset class="bill__plans">
        <legend class="sr-only">方案</legend>
        <label v-for="p in view.plans" :key="p.code" class="bill__plan" :class="{ 'is-chosen': choice === p.code }" :data-testid="`plan-${p.code}`">
          <input v-model="choice" type="radio" name="billing-plan" :value="p.code" />
          <span class="bill__plan-body">
            <strong>{{ p.name }}</strong>
            <span class="ppage__meta">月繳 {{ money(p.monthly_price) }}・年繳 {{ money(p.yearly_price) }}</span>
            <span class="ppage__meta">人數 {{ limitText(p.seats) }}・每種資料 {{ limitText(p.record_limit) }} 筆</span>
            <span v-if="p.module_labels?.length" class="ppage__meta">包含：{{ p.module_labels.join("、") }}</span>
          </span>
        </label>
      </fieldset>
      <div class="ppage__inline">
        <label class="field">
          <span class="field__label">繳費方式</span>
          <select v-model="cycle" data-testid="choose-cycle">
            <option v-for="c in cycles" :key="c.value" :value="c.value">{{ c.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">加購人數</span>
          <input v-model.number="extraSeats" type="number" min="0" step="1" inputmode="numeric" class="num" data-testid="choose-seats" />
          <span v-if="chosen" class="field__hint">每人 {{ money(seatPrice(chosen, cycle)) }}{{ cycleLabel ? `（${cycleLabel}）` : "" }}</span>
        </label>
      </div>
      <p v-if="estimate !== null" class="ppage__meta" data-testid="choose-estimate">預估每期 {{ money(estimate) }}（未稅）</p>
      <p v-if="chooseError" class="ppage__error" role="alert" data-testid="choose-error">{{ chooseError }}</p>
      <p v-if="chooseDone" class="ppage__ok" role="status">{{ chooseDone }}</p>
      <div class="ppage__actions">
        <button
          type="button"
          class="btn btn--primary"
          :disabled="!chosen || !cycle || !seatsValid || store.busy || guard.disabled.value"
          :title="guard.reason.value ?? undefined"
          data-testid="choose-submit"
          @click="choosePlan"
        >
          {{ store.busy ? "處理中…" : "選擇這個方案" }}
        </button>
      </div>
    </section>

    <section v-if="!notOpen" class="ppage__section" data-testid="billing-bills">
      <h2 class="ppage__section-title">帳單</h2>
      <p v-if="billsError" class="ppage__error" role="alert" data-testid="bills-error">{{ billsError }}</p>
      <p v-if="bills.length === 0 && !billsError" class="ppage__empty">還沒有帳單。</p>
      <ul v-else class="ppage__list">
        <li v-for="b in bills" :key="b.id" class="ppage__row" :data-testid="`bill-${b.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ dayText(b.period_start) }}–{{ dayText(b.period_end) }}・{{ b.plan_name ?? "—" }}</span>
            <span class="ppage__meta">
              <span class="num">{{ money(b.total) }}</span>・繳費期限 {{ dayText(b.due_date) }}
              <template v-if="b.paid_at">・{{ dayText(b.paid_at) }} 已付款</template>
              <template v-if="b.einvoice_no">・發票 <span class="num">{{ b.einvoice_no }}</span></template>
            </span>
          </div>
          <span class="badge" :class="{ 'badge--ok': b.status === 'paid', 'badge--warn': b.status === 'open', 'badge--muted': b.status === 'void' }">
            {{ b.status_label ?? b.status }}
          </span>
          <div class="ppage__actions">
            <button
              v-if="b.einvoice_no"
              type="button"
              class="btn btn--sm"
              :disabled="downloading !== null"
              :data-testid="`bill-invoice-${b.id}`"
              @click="downloadInvoice(b)"
            >
              {{ downloading === b.id ? "下載中…" : "下載電子發票" }}
            </button>
          </div>
        </li>
      </ul>
    </section>

    <section class="ppage__section">
      <ExportPanel />
    </section>

    <CancelDialog :open="cancelOpen" :explain="view?.cancel_explain ?? ''" @close="cancelOpen = false" @done="onCancelled" />
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.bill__facts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 8px 16px;
  margin: 0;
}
.bill__facts dt {
  font-size: 0.75rem;
  letter-spacing: 0.08em;
  color: var(--ink-dim);
}
.bill__facts dd {
  margin: 2px 0 0;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.bill__usage {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px 20px;
}
.bill__meter {
  min-width: 0;
}
.bill__plans {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
  margin: 0;
  padding: 0;
  border: 0;
}
.bill__plan {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  cursor: pointer;
  min-width: 0;
}
.bill__plan.is-chosen {
  border-color: var(--accent);
  box-shadow: inset 0 0 0 1px var(--accent);
}
.bill__plan input {
  width: 16px;
  height: 16px;
  min-height: auto;
  margin-top: 3px;
}
.bill__plan-body {
  display: grid;
  gap: 2px;
  min-width: 0;
}
</style>
