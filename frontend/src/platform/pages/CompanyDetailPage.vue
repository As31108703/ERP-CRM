<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import UsageCell from "./UsageCell.vue";
import { CAP, can, dayText, errorText, get, money, PLATFORM_API, write, type CompanyDetail, type PlansView, type PlatformPlan } from "../platformApi";

/**
 * 公司詳情（`companies.read`）：方案與訂閱狀態、用量、老闆的 email 與帳單（只有平台層的資料）。
 * 管理員（`companies.manage`）可以改方案、延長試用、停權與解除停權；這些是敏感操作，
 * 後端要求重新輸入驗證碼時由 `platformApi.write` 開重新驗證對話框，通過後重送一次。
 * 帳務人員（`bills.manage`）從這裡到帳單頁開立或處理這家公司的帳單。
 * 狀態、週期、方案名稱與錯誤訊息都照登後端。
 */
const props = defineProps<{ id: string }>();

const detail = shallowRef<CompanyDetail | null>(null);
const loadError = ref("");
const done = ref("");
const resultEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    detail.value = await get<CompanyDetail>(PLATFORM_API.company(props.id));
  } catch (err) {
    loadError.value = errorText(err);
  }
}
onMounted(load);
watch(() => props.id, load);

const sub = computed(() => detail.value?.subscription ?? null);
const canManage = computed(() => can(CAP.companiesManage));
const canBills = computed(() => can(CAP.billsManage));

// ── 操作對話框 ──
type Action = "plan" | "extend-trial" | "suspend" | "unsuspend";
const TITLES: Record<Action, string> = {
  plan: "改方案",
  "extend-trial": "延長試用",
  suspend: "停權",
  unsuspend: "解除停權",
};
const action = ref<Action | null>(null);
const busy = ref(false);
const error = ref("");
const formId = "pf-company-action";

const plans = shallowRef<PlatformPlan[]>([]);
const planCode = ref("");
const cycle = ref("");
const extraSeats = ref("0");
const days = ref("7");
const reason = ref("");

async function open(next: Action): Promise<void> {
  error.value = "";
  done.value = "";
  action.value = next;
  if (next === "plan") {
    planCode.value = "";
    cycle.value = sub.value?.cycle ?? detail.value?.cycle_options[0]?.value ?? "";
    extraSeats.value = String(sub.value?.extra_seats ?? 0);
    try {
      plans.value = (await get<PlansView>(PLATFORM_API.plans)).plans.filter((p) => p.active);
    } catch (err) {
      error.value = errorText(err);
    }
  } else if (next === "extend-trial") {
    const range = detail.value?.extend_trial_days;
    days.value = String(range ? Math.min(7, range.max) : 7);
  } else if (next === "suspend") {
    reason.value = "";
  }
}

function close(): void {
  if (!busy.value) action.value = null;
}

function body(kind: Action): Record<string, unknown> | string {
  if (kind === "plan") {
    const seats = Number(extraSeats.value);
    if (!planCode.value || !cycle.value) return "請選擇方案與繳費週期。";
    if (!Number.isInteger(seats) || seats < 0) return "加購人數請輸入 0 以上的整數。";
    return { plan_code: planCode.value, cycle: cycle.value, extra_seats: seats };
  }
  if (kind === "extend-trial") {
    const n = Number(days.value);
    const range = detail.value?.extend_trial_days;
    if (!Number.isInteger(n) || (range && (n < range.min || n > range.max))) {
      return range ? `延長天數請輸入 ${range.min} 到 ${range.max} 的整數。` : "延長天數請輸入整數。";
    }
    return { days: n };
  }
  if (kind === "suspend") {
    if (!reason.value.trim()) return "請寫下停權的原因。";
    return { reason: reason.value.trim() };
  }
  return {};
}

const DONE: Record<Action, string> = {
  plan: "已改方案。",
  "extend-trial": "已延長試用。",
  suspend: "已停權，這家公司現在只能查看資料。",
  unsuspend: "已解除停權。",
};

async function submit(): Promise<void> {
  const kind = action.value;
  if (!kind || busy.value || !detail.value) return;
  const payload = body(kind);
  if (typeof payload === "string") {
    error.value = payload;
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    await write("POST", PLATFORM_API.companyAction(detail.value.id, kind), payload);
    action.value = null;
    done.value = DONE[kind];
    await load();
    await nextTick();
    resultEl.value?.focus();
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-company">
    <p><RouterLink :to="{ name: 'companies' }">← 回公司清單</RouterLink></p>
    <p v-if="loadError" class="pf-error" role="alert" data-testid="company-error">{{ loadError }}</p>
    <template v-if="detail">
      <PageHead code="PLATFORM · COMPANY" :title="detail.name" :lead="`統編 ${detail.tax_id}`">
        <template v-if="canManage && sub">
          <button type="button" class="btn" data-testid="company-plan" @click="open('plan')">改方案</button>
          <button type="button" class="btn" data-testid="company-extend-trial" @click="open('extend-trial')">延長試用</button>
          <button v-if="sub.status === 'suspended'" type="button" class="btn" data-testid="company-unsuspend" @click="open('unsuspend')">解除停權</button>
          <button v-else type="button" class="btn btn--danger" data-testid="company-suspend" @click="open('suspend')">停權</button>
        </template>
      </PageHead>
      <div ref="resultEl" tabindex="-1" class="pf-result">
        <p v-if="done" class="pf-ok" role="status" data-testid="company-done">{{ done }}</p>
      </div>

      <section class="pf-section" data-testid="company-subscription">
        <h2 class="pf-section__title">方案與狀態</h2>
        <p v-if="!sub" class="pf-empty">這家公司沒有訂閱資料（未啟用方案與帳單）。</p>
        <dl v-else class="pf-dl">
          <dt>方案</dt>
          <dd data-testid="company-plan-name">{{ detail.plan_name ?? sub.plan_code }}・{{ sub.cycle_label }}</dd>
          <dt>狀態</dt>
          <dd data-testid="company-status">{{ sub.status_label }}</dd>
          <template v-if="sub.suspended_reason">
            <dt>停權原因</dt>
            <dd data-testid="company-suspended-reason">{{ sub.suspended_reason }}</dd>
          </template>
          <dt>加購人數</dt>
          <dd class="num">{{ sub.extra_seats }}</dd>
          <template v-if="sub.trial_ends_at">
            <dt>試用到期</dt>
            <dd>{{ formatDateTime(sub.trial_ends_at) }}</dd>
          </template>
          <template v-if="sub.current_period_end">
            <dt>本期</dt>
            <dd>{{ formatDateTime(sub.current_period_start) }} 到 {{ formatDateTime(sub.current_period_end) }}</dd>
          </template>
          <template v-if="sub.grace_ends_at">
            <dt>寬限到期</dt>
            <dd>{{ formatDateTime(sub.grace_ends_at) }}</dd>
          </template>
          <template v-if="sub.read_only_until">
            <dt>可查看到</dt>
            <dd>{{ formatDateTime(sub.read_only_until) }}</dd>
          </template>
          <template v-if="sub.purge_after">
            <dt>資料刪除日</dt>
            <dd>{{ formatDateTime(sub.purge_after) }}</dd>
          </template>
        </dl>
      </section>

      <section class="pf-section">
        <h2 class="pf-section__title">公司</h2>
        <dl class="pf-dl">
          <dt>成員數</dt>
          <dd class="num">{{ detail.members }}</dd>
          <dt>老闆</dt>
          <dd data-testid="company-owners">{{ detail.owners.map((o) => o.email).join("、") || "—" }}</dd>
          <dt>最後活動時間</dt>
          <dd>{{ formatDateTime(detail.last_activity_at) }}</dd>
          <dt>建立時間</dt>
          <dd>{{ formatDateTime(detail.created_at) }}</dd>
        </dl>
      </section>

      <section class="pf-section">
        <h2 class="pf-section__title">用量</h2>
        <UsageCell :usage="detail.usage" :collections="detail.collections" full />
      </section>

      <section class="pf-section" data-testid="company-bills">
        <div class="pf-section__head">
          <h2 class="pf-section__title">帳單</h2>
          <RouterLink v-if="canBills" :to="{ name: 'bills', query: { company_id: detail.id } }" data-testid="company-bills-link">開立或處理這家公司的帳單</RouterLink>
        </div>
        <p v-if="detail.bills.length === 0" class="pf-empty">還沒有帳單。</p>
        <table v-else class="pf-table">
          <caption class="sr-only">這家公司的帳單</caption>
          <thead>
            <tr>
              <th scope="col">期間</th>
              <th scope="col">方案</th>
              <th scope="col">金額</th>
              <th scope="col">狀態</th>
              <th scope="col">繳費期限</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="b in detail.bills" :key="b.id">
              <td data-label="期間">{{ dayText(b.period_start) }} 到 {{ dayText(b.period_end) }}</td>
              <td data-label="方案">{{ b.plan_name ?? b.plan_code }}</td>
              <td data-label="金額" class="pf-num">{{ money(b.total) }}</td>
              <td data-label="狀態">{{ b.status_label }}</td>
              <td data-label="繳費期限">{{ dayText(b.due_date) }}</td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>

    <Dialog :open="action !== null" :title="action ? TITLES[action] : ''" @close="close">
      <form :id="formId" class="pf-form" novalidate data-testid="company-action-form" @submit.prevent="submit">
        <template v-if="action === 'plan'">
          <label class="field">
            <span class="field__label">方案</span>
            <select v-model="planCode" required data-testid="company-plan-code">
              <option value="">請選擇</option>
              <option v-for="p in plans" :key="p.code" :value="p.code">{{ p.name }}（{{ p.code }}）</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">繳費週期</span>
            <select v-model="cycle" required data-testid="company-plan-cycle">
              <option v-for="o in detail?.cycle_options ?? []" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">加購人數</span>
            <input v-model="extraSeats" type="number" min="0" step="1" inputmode="numeric" class="num" data-testid="company-plan-seats" />
          </label>
          <p class="field__hint">效果與公司自己選方案相同：試用中、唯讀中或已停用的公司會立刻排入開立帳單。</p>
        </template>
        <template v-else-if="action === 'extend-trial'">
          <label class="field">
            <span class="field__label">延長幾天</span>
            <input
              v-model="days"
              type="number"
              :min="detail?.extend_trial_days.min"
              :max="detail?.extend_trial_days.max"
              step="1"
              inputmode="numeric"
              class="num"
              data-testid="company-trial-days"
            />
            <span class="field__hint" data-testid="company-trial-range">
              {{ detail ? `${detail.extend_trial_days.min} 到 ${detail.extend_trial_days.max} 天。` : "" }}試用已到期而唯讀的公司會從現在起恢復試用。
            </span>
          </label>
        </template>
        <template v-else-if="action === 'suspend'">
          <label class="field">
            <span class="field__label">停權原因</span>
            <textarea v-model="reason" rows="3" maxlength="200" required data-testid="company-suspend-reason" />
            <span class="field__hint">只有平台後台看得到。停權期間這家公司只能查看資料。</span>
          </label>
        </template>
        <template v-else-if="action === 'unsuspend'">
          <p class="pf-lead">恢復停權前的狀態；停權期間已付款的帳單會一併入帳，寬限與刪除日期順延停權的天數。</p>
        </template>
        <p v-if="error" class="pf-error" role="alert" data-testid="company-action-error">{{ error }}</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="close">取消</button>
        <button type="submit" class="btn btn--primary" :form="formId" :disabled="busy" data-testid="company-action-submit">
          {{ busy ? "處理中…" : action ? TITLES[action] : "送出" }}
        </button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.pf-result {
  outline: none;
}
.pf-result:empty {
  display: none;
}
</style>
