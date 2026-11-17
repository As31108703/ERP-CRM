<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { AccAction, AccountOut, OpeningStatusOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import AccountPicker from "./components/AccountPicker.vue";
import { asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { invalidateChart, loadChart } from "./components/useChart";
import { fetchOpening, parseAmount, VOUCHER_API, yuan } from "./components/voucherApi";
import WorkflowCard from "./components/WorkflowCard.vue";
import OpeningItemsSection from "./OpeningItemsSection.vue";

/**
 * 開帳精靈：確認科目表 → 新增銀行帳戶 → 輸入期初餘額 → 完成（步驟與狀態由後端給）。
 * 應收、應付、存貨這些統制科目的金額由系統依期初未沖項目與庫存期初開帳單決定，這裡顯示系統的金額與後端說明，
 * 另外可以填「你帳上的數字」（`user_amount`，只用來核對；送出時照後端給的科目與正常方向轉成借或貸）。
 * 期初未沖項目在下面逐筆新增、修改、移除（`OpeningItemsSection`）；開帳傳票過帳後，後端給 `reverse` 時可以沖回。
 * 每個科目只填一個金額：照科目平常的方向記；方向相反的餘額（例如累積虧損）填負數。
 * 目前狀態的說明與可以按的按鈕（儲存、過帳、沒有期初餘額）都照後端的 `state_label`／`actions`。
 */
const store = useWorkspaceStore();

interface OpLine {
  key: number;
  account_id: string;
  account_text: string;
  normal_side: "debit" | "credit";
  amount: string;
}

const status = shallowRef<OpeningStatusOut | null>(null);
const chart = shallowRef<AccountOut[]>([]);
const lines = ref<OpLine[]>([]);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const suspense = ref(false);
const offerSuspense = ref(false);
const adding = ref(false);
/** 統制科目「你帳上的數字」（依角色；空白表示沒有填）。 */
const controlInputs = ref<Record<string, string>>({});
/** 期初未沖項目要重新讀取時加一（過帳、沖回後按鈕會變）。 */
const itemsKey = ref(0);
const reverseReason = ref("");
const reverseError = ref<ApiError | null>(null);
let key = 0;

const sideOf = (accountId: string): "debit" | "credit" => chart.value.find((a) => a.id === accountId)?.normal_side ?? "debit";

async function load(): Promise<void> {
  loadError.value = null;
  try {
    const [s, c] = await Promise.all([fetchOpening(), loadChart().catch(() => [] as AccountOut[])]);
    chart.value = c;
    status.value = s;
    controlInputs.value = Object.fromEntries((s.control ?? []).map((ctl) => [ctl.role, ctl.user_amount === null ? "" : yuan(ctl.user_amount)]));
    lines.value = (s.lines ?? []).map((l) => {
      const side = sideOf(l.account.id);
      const n = side === "debit" ? l.debit - l.credit : l.credit - l.debit;
      return { key: ++key, account_id: l.account.id, account_text: `${l.account.code} ${l.account.name}`, normal_side: side, amount: n ? yuan(n) : "" };
    });
  } catch (err) {
    loadError.value = asApiError(err, "讀不到期初餘額，請稍後再試。");
  }
}
onMounted(() => void load());

const steps = computed(() => status.value?.steps ?? []);
/** 後端給的動作（依權限與狀態）；沒有給就不顯示對應按鈕。 */
const act = (verb: string): AccAction | null => status.value?.actions?.find((a) => a.verb === verb) ?? null;
const saveAction = computed(() => act("save"));
const postAction = computed(() => act("post"));
const skipAction = computed(() => act("skip"));
const reverseAction = computed(() => act("reverse"));
const editable = computed(() => saveAction.value !== null || postAction.value !== null);

/** 統制科目所在的角色；這些科目不能在一般列再填一次。 */
const controlRoles = computed(() => new Set((status.value?.control ?? []).map((c) => c.role)));
const pickable = (a: AccountOut): boolean =>
  !a.system_roles.some((r) => controlRoles.value.has(r)) && !lines.value.some((l) => l.account_id === a.id);

function addLine(a: AccountOut | null): void {
  if (!a) return;
  lines.value.push({ key: ++key, account_id: a.id, account_text: `${a.code} ${a.name}`, normal_side: a.normal_side, amount: "" });
  adding.value = false;
}
function removeLine(i: number): void {
  lines.value.splice(i, 1);
}

function payload(): { lines: { account_id: string; debit: number; credit: number }[] } | string {
  const out: { account_id: string; debit: number; credit: number }[] = [];
  // 統制科目「你帳上的數字」：每個科目送一列（空白送 0 表示清掉），方向照後端給的正常方向
  const seen = new Set<string>();
  for (const c of status.value?.control ?? []) {
    if (!c.account_id || !c.normal_side || seen.has(c.account_id)) continue;
    seen.add(c.account_id);
    const n = parseAmount(controlInputs.value[c.role] ?? "");
    if (n === null) return `「${c.label}」的金額要填整數元，例如 120,000。`;
    const debitSide = (c.normal_side === "debit") === n >= 0;
    out.push({ account_id: c.account_id, debit: debitSide ? Math.abs(n) : 0, credit: debitSide ? 0 : Math.abs(n) });
  }
  for (const l of lines.value) {
    const n = parseAmount(l.amount);
    if (n === null) return `「${l.account_text}」的金額要填整數元，例如 120,000。`;
    if (n === 0) continue;
    const onNormal = n > 0;
    const abs = Math.abs(n);
    const debitSide = (l.normal_side === "debit") === onNormal;
    out.push({ account_id: l.account_id, debit: debitSide ? abs : 0, credit: debitSide ? 0 : abs });
  }
  return { lines: out };
}

async function save(): Promise<boolean> {
  const s = status.value;
  if (!s || store.busy) return false;
  const body = payload();
  if (typeof body === "string") {
    error.value = asApiError(null, body);
    return false;
  }
  const res = await store.run("PATCH", VOUCHER_API.opening, body, { localError: true, recordVersion: s.row_version ?? undefined });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return false;
  }
  return true;
}

async function saveOnly(): Promise<void> {
  error.value = null;
  notice.value = "";
  if (await save()) {
    notice.value = "期初餘額已儲存。";
    await load();
  }
}

async function post(): Promise<void> {
  error.value = null;
  notice.value = "";
  if (saveAction.value && !(await save())) return;
  const res = await store.run<{ result: string | null }>("POST", VOUCHER_API.openingPost, { suspense: suspense.value }, { localError: true });
  if (res === null) {
    const e = asApiError(store.lastError, store.error || "沒有過帳成功，請再試一次。");
    error.value = e;
    if (e instanceof ApiError && e.code === "opening_unbalanced") offerSuspense.value = true;
    await load();
    return;
  }
  invalidateChart();
  offerSuspense.value = false;
  suspense.value = false;
  notice.value = "開帳傳票已過帳，可以開始記帳了。";
  itemsKey.value++;
  await load();
}

async function reverse(): Promise<void> {
  const a = reverseAction.value;
  if (!a || store.busy) return;
  reverseError.value = null;
  notice.value = "";
  const reason = reverseReason.value.trim();
  if (!reason) {
    reverseError.value = asApiError(null, "請填寫沖回的原因，會留在沖回傳票上供日後查閱。");
    return;
  }
  const res = await store.run("POST", VOUCHER_API.openingReverse, { reason }, { localError: true });
  if (res === null) {
    reverseError.value = asApiError(store.lastError, store.error || "沒有沖回成功，請再試一次。");
    return;
  }
  reverseReason.value = "";
  invalidateChart();
  notice.value = "開帳傳票已沖回，可以修改期初餘額後重新過帳。";
  itemsKey.value++;
  await load();
}

async function skip(): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", VOUCHER_API.openingSkip, {}, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  notice.value = "已設定為從今天開始記帳，沒有期初餘額。";
  await load();
}
</script>

<template>
  <div class="ppage" data-testid="page-acc-opening">
    <PageHead code="OPN" title="期初餘額" lead="開始用系統記帳前，把公司現在有多少錢、欠別人多少、別人欠多少記下來，帳才會從正確的起點開始。" />
    <PlainError :error="loadError" testid="opening-load-error" />
    <LoadingNote v-if="!status && !loadError" testid="opening-loading" />
    <p v-if="notice" class="acc-notice" role="status" data-testid="opening-notice">{{ notice }}</p>

    <WorkflowCard v-if="steps.length" title="開帳步驟" :steps="steps" testid="opening-wf" />

    <template v-if="status">
      <p v-if="status.state_label || status.voucher_id" class="ppage__lead" data-testid="opening-state">
        <span v-if="status.state_label">{{ status.state_label }}</span>
        <RouterLink v-if="status.voucher_id" :to="`/erp/accounting/vouchers/${encodeURIComponent(status.voucher_id)}`" data-testid="opening-voucher">打開開帳傳票</RouterLink>
      </p>

      <section class="ppage__section" data-testid="opening-balances">
        <h2 class="ppage__section-title">輸入期初餘額</h2>
        <p class="ppage__lead">照開帳日那天帳上的餘額填正數；方向和平常相反的餘額（例如累積虧損）填負數。不確定的科目可以先空著，請記帳士幫忙確認。</p>

        <ul v-if="status.control.length" class="ppage__list">
          <li v-for="c in status.control" :key="c.role" class="ppage__row" :data-testid="`opening-control-${c.role}`">
            <label class="field acc-op__field">
              <span class="field__label">{{ c.label }}（系統決定）</span>
              <input type="text" class="num" :value="yuan(c.amount)" disabled />
              <span class="field__hint">{{ c.message }}</span>
            </label>
            <label v-if="c.account_id" class="field acc-op__field">
              <span class="field__label">{{ c.label }}：你帳上的數字（核對用，可以空白）</span>
              <input
                v-model="controlInputs[c.role]"
                type="text"
                inputmode="numeric"
                class="num"
                :disabled="!editable"
                :data-testid="`opening-control-input-${c.role}`"
              />
            </label>
          </li>
        </ul>

        <ul class="ppage__list">
          <li v-for="(l, i) in lines" :key="l.key" class="ppage__row">
            <label class="field acc-op__field">
              <span class="field__label">{{ l.account_text }}</span>
              <input v-model="l.amount" type="text" inputmode="numeric" class="num" :disabled="!editable" :data-testid="`opening-amount-${l.account_id}`" />
            </label>
            <div v-if="editable" class="ppage__actions">
              <button type="button" class="btn btn--sm btn--ghost" @click="removeLine(i)">移除</button>
            </div>
          </li>
        </ul>

        <template v-if="editable">
          <button v-if="!adding" type="button" class="btn btn--sm" data-testid="opening-add" @click="adding = true">加一個科目</button>
          <div v-else class="acc-op__picker">
            <AccountPicker :model-value="null" :filter="pickable" testid="opening-picker" @pick="addLine" />
            <button type="button" class="btn btn--sm btn--ghost" @click="adding = false">取消</button>
          </div>
        </template>

        <PlainError :error="error" testid="opening-error" />
        <label v-if="offerSuspense && editable" class="ppage__check">
          <input v-model="suspense" type="checkbox" data-testid="opening-suspense" />
          <span data-testid="opening-suspense-label">把差額記到期初待確認（之後請記帳士調整）</span>
        </label>

        <div v-if="editable" class="ppage__actions">
          <button v-if="postAction" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="opening-post" @click="post">{{ postAction.label }}</button>
          <button v-if="saveAction" type="button" class="btn" :disabled="store.busy" data-testid="opening-save" @click="saveOnly">{{ saveAction.label }}</button>
        </div>
      </section>

      <OpeningItemsSection v-if="status.open_item_roles?.length" :roles="status.open_item_roles" :reload-key="itemsKey" @changed="load" />

      <section v-if="reverseAction" class="ppage__section" data-testid="opening-reverse">
        <h2 class="ppage__section-title">要修改期初餘額？</h2>
        <p v-if="reverseAction.hint" class="ppage__lead">{{ reverseAction.hint }}</p>
        <label class="field">
          <span class="field__label">沖回的原因 *</span>
          <textarea v-model="reverseReason" rows="2" maxlength="500" data-testid="opening-reverse-reason" />
        </label>
        <PlainError :error="reverseError" testid="opening-reverse-error" />
        <div class="ppage__actions">
          <button type="button" class="btn" :disabled="store.busy" data-testid="opening-reverse-submit" @click="reverse">{{ reverseAction.label }}</button>
        </div>
      </section>

      <section v-if="skipAction" class="ppage__section">
        <h2 class="ppage__section-title">剛成立、沒有期初餘額？</h2>
        <p class="ppage__lead">公司剛成立、之前沒有任何帳，可以直接從今天開始記帳。</p>
        <div class="ppage__actions">
          <button type="button" class="btn btn--ghost" :disabled="store.busy" data-testid="opening-skip" @click="skip">{{ skipAction.label }}</button>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-op__field {
  flex: 1 1 260px;
  min-width: 0;
}
.acc-op__picker {
  display: grid;
  gap: 6px;
}
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
