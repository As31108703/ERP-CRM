<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../../api/client";
import type { AccAction, BankAccountOut, CheckOut } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import PageHead from "../../../shared/PageHead.vue";
import { type AccOption, asApiError, fetchBankAccounts } from "../components/accountingApi";
import PlainError from "../components/PlainError.vue";
import { todayTaipei, yuan } from "../components/voucherApi";
import { fetchChecks, fetchMoneyOptions, MONEY_API } from "./moneyApi";
import "./money.css";

/**
 * 支票：收到的票與開出去的票，到期日、金額、狀態（後端的 `status_label`）。按鈕只照每張票的 `actions`：
 * `clear`（兌現：選存入或扣款的銀行帳戶與日期）、`bounce`（退票：日期與原因）；不認得的動作不顯示。
 */
const store = useWorkspaceStore();
const statuses = shallowRef<AccOption[]>([]);
const status = ref("");
const items = shallowRef<CheckOut[]>([]);
const banks = shallowRef<BankAccountOut[]>([]);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = null;
  try {
    const list = await fetchChecks(status.value);
    if (mine === seq) items.value = list;
  } catch (err) {
    if (mine === seq) loadError.value = asApiError(err, "讀不到支票，請稍後再試。");
  } finally {
    if (mine === seq) loading.value = false;
  }
}

const KNOWN = new Set(["clear", "bounce"]);
const actionsOf = (c: CheckOut) => (c.actions ?? []).filter((a) => KNOWN.has(a.verb));

const panel = ref<{ check: CheckOut; action: AccAction } | null>(null);
const pDate = ref("");
const pBank = ref("");
const pReason = ref("");
const panelError = ref<ApiError | null>(null);
const notice = ref("");

function openPanel(c: CheckOut, a: AccAction): void {
  panel.value = { check: c, action: a };
  pDate.value = todayTaipei();
  pBank.value = "";
  pReason.value = "";
  panelError.value = null;
  notice.value = "";
}

async function submit(): Promise<void> {
  const p = panel.value;
  if (!p || store.busy) return;
  panelError.value = null;
  let body: Record<string, unknown>;
  if (p.action.verb === "clear") {
    if (!pBank.value) {
      panelError.value = asApiError(null, "請選擇是哪個銀行帳戶。");
      return;
    }
    body = { bank_account_id: pBank.value, date: pDate.value };
  } else {
    if (!pReason.value.trim()) {
      panelError.value = asApiError(null, "請填寫退票原因。");
      return;
    }
    body = { date: pDate.value, reason: pReason.value.trim() };
  }
  const res = await store.run("POST", MONEY_API.check(p.check.id, p.action.verb), body, { localError: true, recordVersion: p.check.row_version });
  if (res === null) {
    panelError.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  notice.value = `已完成：${p.action.label}（票號 ${p.check.check_no}）。`;
  panel.value = null;
  await load();
}

const docLink = (c: CheckOut) =>
  c.receipt_id ? `/erp/money/receipts/${encodeURIComponent(c.receipt_id)}` : c.payment_id ? `/erp/money/payments/${encodeURIComponent(c.payment_id)}` : null;

onMounted(() => {
  void load();
  fetchMoneyOptions()
    .then((o) => (statuses.value = o.check_statuses))
    .catch(() => (statuses.value = []));
  fetchBankAccounts()
    .then((r) => (banks.value = (r.items ?? []).filter((b) => !b.archived_at)))
    .catch(() => (banks.value = []));
});
</script>

<template>
  <div class="ppage" data-testid="page-checks">
    <PageHead code="CK" title="支票" lead="收到和開出去的支票。到期兌現或被退票時，在這裡按一下就好。" />
    <section class="ppage__section">
      <form v-if="statuses.length" class="ppage__inline" novalidate @submit.prevent="load">
        <label class="field">
          <span class="field__label">狀態</span>
          <select v-model="status" data-testid="checks-status" @change="load">
            <option value="">全部</option>
            <option v-for="o in statuses" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
      </form>
      <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
      <PlainError :error="loadError" testid="checks-error" />
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">沒有支票。</p>
      <ul class="ppage__list">
        <li v-for="c in items" :key="c.id" class="ppage__row" :data-testid="`check-row-${c.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ c.direction_label }} · 票號 {{ c.check_no }}</span>
            <span class="ppage__meta">
              {{ c.party_name ?? "" }} · 到期 {{ c.due_date }} · <span class="num">{{ yuan(c.amount) }}</span> 元 · {{ c.status_label }}
              <template v-if="docLink(c)"> · <RouterLink :to="docLink(c)!">看單據</RouterLink></template>
            </span>
          </div>
          <div class="ppage__actions">
            <button v-for="a in actionsOf(c)" :key="a.verb" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`check-${a.verb}-${c.id}`" @click="openPanel(c, a)">{{ a.label }}</button>
          </div>
          <form v-if="panel && panel.check.id === c.id" class="money-form check-panel" novalidate data-testid="check-panel" @submit.prevent="submit">
            <p v-if="panel.action.hint" class="money-note money-form__wide">{{ panel.action.hint }}</p>
            <label class="field">
              <span class="field__label">日期 *</span>
              <input v-model="pDate" type="date" data-testid="check-date" />
            </label>
            <label v-if="panel.action.verb === 'clear'" class="field">
              <span class="field__label">銀行帳戶 *</span>
              <select v-model="pBank" data-testid="check-bank">
                <option value="">（請選擇）</option>
                <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
              </select>
            </label>
            <label v-else class="field">
              <span class="field__label">退票原因 *</span>
              <input v-model="pReason" type="text" maxlength="200" data-testid="check-reason" />
            </label>
            <div class="money-form__wide">
              <PlainError :error="panelError" testid="check-error" />
            </div>
            <div class="money-form__submit">
              <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="check-confirm">{{ panel.action.label }}</button>
              <button type="button" class="btn btn--ghost" @click="panel = null">取消</button>
            </div>
          </form>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
<style scoped>
.check-panel {
  grid-column: 1 / -1;
  width: 100%;
}
</style>
