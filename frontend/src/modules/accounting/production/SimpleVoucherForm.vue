<script setup lang="ts">
import { computed, onMounted, ref, shallowRef } from "vue";
import type { AccountOut, BankAccountOut } from "../../../api/types";
import AccountPicker from "./components/AccountPicker.vue";
import { fetchBankAccounts } from "./components/accountingApi";
import PartyPicker from "./components/PartyPicker.vue";
import { loadChart } from "./components/useChart";
import { type LineIn, parseAmount, todayTaipei } from "./components/voucherApi";

/**
 * 「我不懂借貸」模式：只問錢從哪裡來、用在什麼地方、多少錢。送出時組成兩列：
 * 用途那一列記在左邊（借）、來源那一列記在右邊（貸），平衡由兩列同金額保證。
 */
/** `fixedDate`：期別固定了傳票日期（決算調整期）時不讓使用者選日期，直接送這一天。 */
const props = withDefaults(defineProps<{ busy?: boolean; disabled?: boolean; fixedDate?: string | null }>(), { busy: false, disabled: false, fixedDate: null });
const emit = defineEmits<{ submit: [payload: { voucher_date: string; summary: string; lines: LineIn[] }, post: boolean] }>();

type SourceKind = "cash" | "bank" | "account";

const chart = shallowRef<AccountOut[]>([]);
const banks = shallowRef<BankAccountOut[]>([]);
onMounted(async () => {
  const [c, b] = await Promise.allSettled([loadChart(), fetchBankAccounts()]);
  chart.value = c.status === "fulfilled" ? c.value : [];
  banks.value = b.status === "fulfilled" ? (b.value.items ?? []).filter((x) => !x.archived_at) : [];
});

/** 現金科目是系統角色 `cash` 所在、可入帳的科目（科目表由後端決定）。 */
const cashAccount = computed(() => chart.value.find((a) => a.postable && !a.archived && a.system_roles.includes("cash")) ?? null);

const voucherDate = ref(todayTaipei());
const summary = ref("");
const sourceKind = ref<SourceKind | null>(null);
const bankId = ref("");
const sourceAccountId = ref<string | null>(null);
const useAccount = ref<AccountOut | null>(null);
const useAccountId = ref<string | null>(null);
const partyKind = ref<"customer" | "supplier">("customer");
const partyId = ref<string | null>(null);
const amount = ref("");
const error = ref("");

const sourceId = computed<string | null>(() => {
  if (sourceKind.value === "cash") return cashAccount.value?.id ?? null;
  if (sourceKind.value === "bank") return banks.value.find((b) => b.id === bankId.value)?.account_id ?? null;
  if (sourceKind.value === "account") return sourceAccountId.value;
  return null;
});
const sourceAccount = computed(() => chart.value.find((a) => a.id === sourceId.value) ?? null);

function onUse(a: AccountOut | null): void {
  useAccount.value = a;
  partyId.value = null;
}

function submit(post: boolean): void {
  error.value = "";
  if (props.busy || props.disabled) return;
  const src = sourceId.value;
  const use = useAccountId.value;
  const n = parseAmount(amount.value);
  if (!src) error.value = "請選擇錢從哪裡來。";
  else if (!use) error.value = "請選擇錢用在什麼地方。";
  else if (n === null || n === 0) error.value = "請填寫金額（整數元，例如 21,000）。";
  else if (!summary.value.trim()) error.value = "請簡單說明這筆錢的用途，例如「11 月店面房租」。";
  else if (!props.fixedDate && !voucherDate.value) error.value = "請填寫日期。";
  if (error.value || !src || !use || n === null) return;
  const useLine: LineIn = { account_id: use, debit: n, credit: 0 };
  if (useAccount.value?.requires_party && partyId.value) {
    useLine.party_kind = partyKind.value;
    useLine.party_id = partyId.value;
  }
  emit("submit", { voucher_date: props.fixedDate || voucherDate.value, summary: summary.value.trim(), lines: [useLine, { account_id: src, debit: 0, credit: n }] }, post);
}
</script>

<template>
  <form class="ppage__form acc-simple" novalidate data-testid="simple-form" @submit.prevent="submit(true)">
    <p v-if="fixedDate" class="ppage__meta" data-testid="simple-fixed-date">傳票日期：{{ fixedDate }}（決算調整期固定是年度最後一天）</p>
    <label v-else class="field">
      <span class="field__label">日期 *</span>
      <input v-model="voucherDate" type="date" :disabled="disabled" data-testid="simple-date" />
    </label>
    <fieldset class="ppage__checks">
      <legend>錢從哪裡來 *</legend>
      <label class="ppage__check">
        <input v-model="sourceKind" type="radio" value="cash" :disabled="disabled || !cashAccount" data-testid="simple-source-kind-cash" />
        現金<template v-if="cashAccount">（{{ cashAccount.code }} {{ cashAccount.name }}）</template>
      </label>
      <label class="ppage__check">
        <input v-model="sourceKind" type="radio" value="bank" :disabled="disabled" data-testid="simple-source-kind-bank" />
        銀行帳戶
      </label>
      <label class="ppage__check">
        <input v-model="sourceKind" type="radio" value="account" :disabled="disabled" data-testid="simple-source-kind-account" />
        其他（自己選科目）
      </label>
    </fieldset>
    <label v-if="sourceKind === 'bank'" class="field">
      <span class="field__label">哪個銀行帳戶</span>
      <select v-model="bankId" :disabled="disabled" data-testid="simple-source-bank">
        <option value="">（請選擇）</option>
        <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
      </select>
      <span v-if="banks.length === 0" class="field__hint">還沒有銀行帳戶，請先到「銀行帳戶」新增。</span>
    </label>
    <AccountPicker v-if="sourceKind === 'account'" v-model="sourceAccountId" :disabled="disabled" testid="simple-source" />
    <p v-if="sourceAccount && sourceKind !== 'cash'" class="field__hint" data-testid="simple-source-account">會記在：{{ sourceAccount.code }} {{ sourceAccount.name }}</p>

    <div class="field">
      <span class="field__label">用在什麼地方 *</span>
      <AccountPicker v-model="useAccountId" :disabled="disabled" testid="simple-use" @pick="onUse" />
    </div>
    <PartyPicker
      v-if="useAccount?.requires_party"
      v-model="partyId"
      :kind="partyKind"
      :disabled="disabled"
      testid="simple-party"
      @update:kind="partyKind = $event"
    />

    <label class="field">
      <span class="field__label">金額（元）*</span>
      <input v-model="amount" type="text" inputmode="numeric" class="num" :disabled="disabled" data-testid="simple-amount" />
    </label>
    <label class="field">
      <span class="field__label">說明 *</span>
      <input v-model="summary" type="text" maxlength="200" placeholder="例如：11 月店面房租" :disabled="disabled" data-testid="simple-summary" />
    </label>
    <p v-if="error" class="ppage__error" role="alert" data-testid="simple-error">{{ error }}</p>
    <div v-if="!disabled" class="ppage__actions">
      <button type="button" class="btn btn--primary" :disabled="busy" data-testid="simple-post" @click="submit(true)">存檔並過帳</button>
      <button type="button" class="btn btn--ghost" :disabled="busy" data-testid="simple-draft" @click="submit(false)">先存成草稿</button>
    </div>
  </form>
</template>

<style scoped src="../../company/prod.css"></style>
