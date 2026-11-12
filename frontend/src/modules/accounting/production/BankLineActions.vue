<script setup lang="ts">
import { computed, ref, shallowRef } from "vue";
import { RouterLink, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, BankAccountOut, BankLineOut, ChannelAccountOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { asApiError, fetchBankAccounts } from "./components/accountingApi";
import { inAppPath } from "./components/links";
import PlainError from "./components/PlainError.vue";
import { bankLineDocPath, fetchChannelAccounts, RECON_API } from "./components/reconApi";
import "./money/money.css";

/**
 * 一筆銀行明細可以怎麼處理。按鈕只照後端給的 `line.actions`（文字是後端的 `label`），前端只認得動詞：
 * - `receipt`／`payment`／`expense`：開新的收款、付款、費用單，日期、金額、帳戶與明細 id 用 query 帶入；
 * - `bank_fee`／`interest_income`／`vat_payment`：直接記下來（先顯示後端的 `hint` 再按確認）；
 * - `transfer`：選轉到自己的哪個帳戶；`platform_payout`：選哪個通路帳號；`ignore`：原因必填。
 * - `unresolve`（已處理或已忽略的明細）：先顯示後端的 `hint`（會沖回哪張傳票等），原因必填。
 * - 帶 `to` 的動作（例如已開草稿時的 `open_draft`「開啟草稿」）是站內連結。
 * 不認得、也沒有 `to` 的動詞不顯示。
 */
const props = defineProps<{ line: BankLineOut; bankAccountId: string }>();
const emit = defineEmits<{ done: [message: string] }>();

const router = useRouter();
const store = useWorkspaceStore();

const QUICK = new Set(["bank_fee", "interest_income", "vat_payment"]);
const PANEL = new Set([...QUICK, "transfer", "platform_payout", "ignore", "unresolve"]);
/** 要填原因的動作與欄位文字。 */
const REASON: Record<string, { label: string; placeholder: string; missing: string }> = {
  ignore: { label: "為什麼忽略 *", placeholder: "例如：沖正交易，和 11/10 那筆成對", missing: "請填寫忽略的原因（例如：沖正交易，和另一筆成對）。" },
  unresolve: { label: "為什麼取消 *", placeholder: "例如：對錯單據了", missing: "請填寫取消的原因（例如：對錯單據了）。" },
};
const reasonOf = computed(() => (panel.value ? REASON[panel.value.verb] ?? null : null));
const linkOf = (a: AccAction) => inAppPath(a.to);
const known = (a: AccAction) => linkOf(a) !== null || PANEL.has(a.verb) || bankLineDocPath(a.verb, props.line, props.bankAccountId) !== null;
const actions = computed(() => (props.line.actions ?? []).filter(known));

const panel = ref<AccAction | null>(null);
const toBank = ref("");
const channel = ref("");
const reason = ref("");
const error = ref<ApiError | null>(null);
const banks = shallowRef<BankAccountOut[]>([]);
const channels = shallowRef<ChannelAccountOut[]>([]);

/** 轉帳只能轉到自己的另一個帳戶（不含這份對帳單的帳戶）。 */
const otherBanks = computed(() => banks.value.filter((b) => b.id !== props.bankAccountId));

async function open(a: AccAction): Promise<void> {
  error.value = null;
  const to = bankLineDocPath(a.verb, props.line, props.bankAccountId);
  if (to) {
    await router.push(to);
    return;
  }
  panel.value = a;
  toBank.value = "";
  channel.value = "";
  reason.value = "";
  try {
    if (a.verb === "transfer" && !banks.value.length) banks.value = ((await fetchBankAccounts()).items ?? []).filter((b) => !b.archived_at);
    if (a.verb === "platform_payout" && !channels.value.length) channels.value = await fetchChannelAccounts();
  } catch (err) {
    error.value = asApiError(err, "讀不到可以選的帳戶，請稍後再試。");
  }
}

function request(a: AccAction): { url: string; body: Record<string, unknown> } | string {
  const asks = REASON[a.verb];
  if (asks) {
    if (!reason.value.trim()) return asks.missing;
    const url = a.verb === "ignore" ? RECON_API.ignoreLine(props.line.id) : RECON_API.unresolveLine(props.line.id);
    return { url, body: { reason: reason.value.trim() } };
  }
  const body: Record<string, unknown> = { action: a.verb };
  if (a.verb === "transfer") {
    if (!toBank.value) return "請選擇轉到哪個帳戶。";
    body.to_bank_account_id = toBank.value;
  }
  if (a.verb === "platform_payout") {
    if (!channel.value) return "請選擇是哪個通路帳號撥的款。";
    body.channel_account_id = channel.value;
  }
  return { url: RECON_API.resolveLine(props.line.id), body };
}

async function submit(): Promise<void> {
  const a = panel.value;
  if (!a || store.busy) return;
  error.value = null;
  const req = request(a);
  if (typeof req === "string") {
    error.value = asApiError(null, req);
    return;
  }
  const res = await store.run("POST", req.url, req.body, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  panel.value = null;
  emit("done", `已完成：${a.label}。`);
}
</script>

<template>
  <div class="line-actions">
    <div v-if="actions.length" class="ppage__actions" :data-testid="`line-${line.id}-actions`">
      <template v-for="a in actions" :key="a.verb">
      <RouterLink v-if="linkOf(a)" :to="linkOf(a)!" class="btn btn--sm" :data-testid="`line-${line.id}-${a.verb}`">{{ a.label }}</RouterLink>
      <button
        v-else
        type="button"
        class="btn btn--sm"
        :class="{ 'btn--ghost': a.verb === 'ignore' || a.verb === 'unresolve' }"
        :disabled="store.busy"
        :data-testid="`line-${line.id}-${a.verb}`"
        @click="open(a)"
      >
        {{ a.label }}
      </button>
      </template>
    </div>
    <form v-if="panel" class="money-form line-actions__panel" novalidate :data-testid="`line-${line.id}-panel`" @submit.prevent="submit">
      <p v-if="panel.hint" class="money-note money-form__wide">{{ panel.hint }}</p>
      <label v-if="panel.verb === 'transfer'" class="field">
        <span class="field__label">轉到哪個帳戶 *</span>
        <select v-model="toBank" :data-testid="`line-${line.id}-to-bank`">
          <option value="">（請選擇）</option>
          <option v-for="b in otherBanks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
        </select>
      </label>
      <label v-else-if="panel.verb === 'platform_payout'" class="field">
        <span class="field__label">哪個通路帳號撥的款 *</span>
        <select v-model="channel" :data-testid="`line-${line.id}-channel`">
          <option value="">（請選擇）</option>
          <option v-for="c in channels" :key="c.id" :value="c.id">{{ c.display_name }}</option>
        </select>
      </label>
      <label v-else-if="reasonOf" class="field money-form__wide">
        <span class="field__label">{{ reasonOf.label }}</span>
        <input v-model="reason" type="text" maxlength="200" :placeholder="reasonOf.placeholder" :data-testid="`line-${line.id}-reason`" />
      </label>
      <div class="money-form__wide">
        <PlainError :error="error" :testid="`line-${line.id}-error`" />
      </div>
      <div class="money-form__submit">
        <button type="submit" class="btn btn--primary" :disabled="store.busy" :data-testid="`line-${line.id}-confirm`">{{ panel.label }}</button>
        <button type="button" class="btn btn--ghost" @click="panel = null">取消</button>
      </div>
    </form>
    <PlainError v-else :error="error" :testid="`line-${line.id}-error`" />
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.line-actions {
  display: grid;
  gap: 8px;
  width: 100%;
}
.line-actions__panel {
  width: 100%;
}
</style>
