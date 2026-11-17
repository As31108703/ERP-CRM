<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { BankAccountOut, BankStatementListItem } from "../../../api/types";
import PageHead from "../../shared/PageHead.vue";
import ImportWizard, { type Batch } from "../../shared/production/ImportWizard.vue";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import { asApiError, fetchBankAccounts } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";
import { fetchStatements } from "./components/reconApi";
import { yuan } from "./components/voucherApi";
import "./money/money.css";

/**
 * 銀行對帳：上傳網銀匯出的對帳單檔（共用的檔案匯入精靈，種類 `bank_statement`），下面列出匯入過的對帳單。
 * 帳戶可以不選：檔案裡有帳號時後端以帳號找帳戶，公司只有一個帳戶時後端預設它。
 */
const banks = shallowRef<BankAccountOut[]>([]);
const banksLoaded = ref(false);
const banksError = ref<ApiError | null>(null);
/** 這次匯入的帳戶（送給匯入精靈）。 */
const bankId = ref("");
/** 下方清單只看哪個帳戶（與匯入的帳戶分開，避免篩選清單時把檔案匯進錯的帳戶）。 */
const filterId = ref("");
const statements = shallowRef<BankStatementListItem[]>([]);
const listError = ref<ApiError | null>(null);
const listLoaded = ref(false);
const result = ref<Batch | null>(null);
const wizardKey = ref(0);
let seq = 0;

const params = computed<Record<string, unknown>>(() => (bankId.value ? { bank_account_id: bankId.value } : {}));
const newStatementId = computed(() => {
  const r = result.value?.result as { statement_id?: unknown } | null | undefined;
  return typeof r?.statement_id === "string" ? r.statement_id : null;
});

async function loadList(): Promise<void> {
  const mine = ++seq;
  listError.value = null;
  try {
    const list = await fetchStatements(filterId.value);
    if (mine === seq) statements.value = list;
  } catch (err) {
    if (mine === seq) listError.value = asApiError(err, "讀不到匯入過的對帳單，請稍後再試。");
  } finally {
    if (mine === seq) listLoaded.value = true;
  }
}

function onDone(b: Batch): void {
  result.value = b;
  void loadList();
}

function again(): void {
  result.value = null;
  wizardKey.value += 1;
}

watch(filterId, () => void loadList());
onMounted(async () => {
  try {
    const res = await fetchBankAccounts();
    banks.value = (res.items ?? []).filter((b) => !b.archived_at);
    if (banks.value.length === 1) bankId.value = banks.value[0].id;
  } catch (err) {
    banksError.value = asApiError(err, "讀不到銀行帳戶，請稍後再試。");
  } finally {
    banksLoaded.value = true;
  }
  void loadList();
});

const period = (s: BankStatementListItem) => `${s.period_from} ～ ${s.period_to}`;
const statementPath = (id: string) => `/erp/accounting/bank/${encodeURIComponent(id)}`;
</script>

<template>
  <div class="ppage" data-testid="page-bank">
    <PageHead code="BK" title="銀行對帳" lead="把網路銀行匯出的對帳單檔丟進來，系統會找出能對上的單據；對不上的再由你決定。" />
    <WorkerBanner />
    <PlainError :error="banksError" testid="bank-accounts-error" />
    <LoadingNote v-if="!banksLoaded" testid="bank-loading" />
    <p v-if="banksLoaded && !banksError && !banks.length" class="ppage__empty" data-testid="bank-no-accounts">
      還沒有銀行帳戶。請先到<RouterLink to="/erp/accounting/bank-accounts">銀行帳戶</RouterLink>新增，才能匯入對帳單。
    </p>

    <section v-else-if="!result" class="ppage__section">
      <h2 class="ppage__section-title">匯入對帳單</h2>
      <label class="field">
        <span class="field__label">這份對帳單是哪個帳戶的？</span>
        <select v-model="bankId" data-testid="bank-account">
          <option value="">（檔案裡有帳號就不用選）</option>
          <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
        </select>
      </label>
      <ImportWizard :key="wizardKey" kind="bank_statement" :params="params" @done="onDone" />
    </section>

    <section v-else class="ppage__section" data-testid="bank-import-result">
      <h2 class="ppage__section-title">匯入完成</h2>
      <p v-for="n in result.notices ?? []" :key="n" class="ppage__meta">{{ n }}</p>
      <div class="ppage__actions">
        <RouterLink v-if="newStatementId" :to="statementPath(newStatementId)" class="btn btn--primary" data-testid="bank-import-open">開始對帳</RouterLink>
        <button type="button" class="btn" data-testid="bank-import-again" @click="again">再匯入另一份</button>
      </div>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">匯入過的對帳單</h2>
      <label v-if="banks.length > 1" class="field">
        <span class="field__label">只看哪個帳戶</span>
        <select v-model="filterId" data-testid="bank-filter">
          <option value="">全部帳戶</option>
          <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
        </select>
      </label>
      <PlainError :error="listError" testid="bank-statements-error" />
      <LoadingNote v-if="!listLoaded" testid="bank-statements-loading" />
      <p v-if="listLoaded && !listError && !statements.length" class="ppage__empty">還沒有匯入過對帳單。</p>
      <ul class="ppage__list" data-testid="bank-statements">
        <li v-for="s in statements" :key="s.id" class="ppage__row">
          <div class="ppage__main">
            <RouterLink :to="statementPath(s.id)" class="ppage__name" :data-testid="`bank-statement-${s.id}`">{{ s.bank_account_name }} · {{ period(s) }}</RouterLink>
            <span class="ppage__meta">
              期初 <span class="num">{{ yuan(s.opening_balance) }}</span> 元 · 期末 <span class="num">{{ yuan(s.closing_balance) }}</span> 元 · 共 {{ s.line_count }} 筆
              <template v-if="s.unmatched_count"> · <strong>還有 {{ s.unmatched_count }} 筆要處理</strong></template>
              <template v-else> · 都處理好了</template>
            </span>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
