<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../../api/client";
import type { BankAccountOut, CashDocOut, OpenItemOut } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import PageHead from "../../../shared/PageHead.vue";
import DocPage from "../../../shared/production/DocPage.vue";
import { docPath } from "../../../shared/production/routes";
import { type AccOption, asApiError, fetchBankAccounts } from "../components/accountingApi";
import PartyPicker from "../components/PartyPicker.vue";
import PlainError from "../components/PlainError.vue";
import LoadingNote from "../components/LoadingNote.vue";
import { bankLinePrefill } from "../components/reconApi";
import { parseAmount, todayTaipei, yuan } from "../components/voucherApi";
import AllocationList from "./AllocationList.vue";
import MoneyDocActions from "./MoneyDocActions.vue";
import { type CashDocConfig, fetchMoneyOptions, fetchOpenItems, fetchSuggest, LABEL_DEBOUNCE_MS, type PartyRef } from "./moneyApi";
import { useMoneyDoc } from "./useMoneyDoc";
import "./money.css";

const props = defineProps<{ cfg: CashDocConfig }>();

const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
/** `/new` 路由沒有 `:id`（與 `/:id` 的 "new" 同義）。 */
const docId = computed(() => String(route.params.id ?? "new"));
const isNew = computed(() => docId.value === "new");
const { doc, loadError, error, notice, load, run, editable, secondary } = useMoneyDoc<CashDocOut>(props.cfg.base);

const methods = shallowRef<AccOption[]>([]);
const optionsFailed = ref(false);
const banks = shallowRef<BankAccountOut[]>([]);
const banksFailed = ref(false);

/* ── 表單 ───────────────────────────── */
const blankForm = () => ({
  doc_date: todayTaipei(),
  party_kind: props.cfg.partyKinds[0]?.value as string,
  party_id: null as string | null,
  party_name: null as string | null,
  amount: "",
  fee: "",
  method: "",
  bank_account_id: "",
  check_no: "",
  check_due_date: "",
  notes: "",
});
const form = reactive(blankForm());
const allocs = ref<Record<string, string>>({});
const items = shallowRef<OpenItemOut[]>([]);
const formError = ref<ApiError | null>(null);
let itemSeq = 0;

const party = computed<PartyRef | null>(() => {
  if (form.party_kind === "none") return { kind: "none", id: null };
  return form.party_id ? { kind: form.party_kind, id: form.party_id } : null;
});

async function loadItems(): Promise<void> {
  const mine = ++itemSeq;
  const p = party.value;
  if (!p) {
    items.value = [];
    return;
  }
  try {
    const list = await fetchOpenItems(props.cfg.side, p);
    if (mine === itemSeq) items.value = list;
  } catch (err) {
    if (mine === itemSeq) {
      items.value = [];
      formError.value = asApiError(err, "讀不到還沒結清的單據，請稍後再試。");
    }
  }
}

/**
 * 多收（多付）的說明由後端依目前的金額、匯費與勾選合計組好（`excess_label`；沒有多出來或沒有對象時是 null），
 * 前端照登，不自己判斷匯費算不算、多出來的錢怎麼記。
 */
const excessLabel = ref<string | null>(null);
let suggestSeq = 0;
let labelTimer: ReturnType<typeof setTimeout> | null = null;

function inputs(): { p: PartyRef; amount: number; fee: number } | null {
  const p = party.value;
  const amount = parseAmount(form.amount) ?? 0;
  const fee = parseAmount(form.fee) ?? 0;
  return p && amount > 0 && fee >= 0 ? { p, amount, fee } : null;
}

/**
 * 問後端的建議。`fill` 為 true（填好金額、匯費或換對象）時依建議（由舊到新沖滿）重新勾選；
 * 為 false（使用者自己改了勾選）時帶目前勾選合計 `allocated`，只更新說明，不動勾選。
 */
async function suggest(fill = true): Promise<void> {
  const mine = ++suggestSeq;
  const got = inputs();
  if (!got) {
    excessLabel.value = null;
    return;
  }
  const allocated = fill ? null : Object.values(allocs.value).reduce((s, t) => s + (parseAmount(t) ?? 0), 0);
  try {
    const res = await fetchSuggest(props.cfg.side, got.p, got.amount, got.fee, allocated, form.method);
    if (mine !== suggestSeq) return;
    if (fill) {
      const next: Record<string, string> = {};
      for (const r of res.items) next[r.open_item_id] = yuan(r.amount);
      allocs.value = next;
    }
    excessLabel.value = res.excess_label ?? null;
  } catch (err) {
    if (mine === suggestSeq) formError.value = asApiError(err, "沒辦法自動勾選，請自己勾選要抵的單據。");
  }
}

function onAllocs(next: Record<string, string>): void {
  allocs.value = next;
  if (labelTimer) clearTimeout(labelTimer);
  labelTimer = setTimeout(() => void suggest(false), LABEL_DEBOUNCE_MS);
}
onBeforeUnmount(() => {
  if (labelTimer) clearTimeout(labelTimer);
});

function onPartyPick(): void {
  allocs.value = {};
  excessLabel.value = null;
  void loadItems().then(() => suggest());
}
function onPartyKind(kind: string): void {
  form.party_kind = kind;
  form.party_id = null;
  form.party_name = null;
  onPartyPick();
}

function fillFrom(d: CashDocOut): void {
  form.doc_date = d.doc_date;
  form.party_kind = d.party_kind ?? "none";
  form.party_id = d.party_id;
  form.party_name = d.party_name;
  form.amount = yuan(d.amount);
  form.fee = d.fee ? yuan(d.fee) : "";
  form.method = d.method;
  form.bank_account_id = d.bank_account_id ?? "";
  form.check_no = d.check_no ?? "";
  form.check_due_date = d.check_due_date ?? "";
  form.notes = typeof d.notes === "string" ? d.notes : "";
  const next: Record<string, string> = {};
  for (const a of d.allocations ?? []) next[a.open_item_id] = yuan(a.amount);
  allocs.value = next;
  excessLabel.value = d.excess_label ?? null;
  void loadItems();
}

/** 從銀行對帳明細開的新單據（query 帶 `bank_line_id`、日期、金額、帳戶）；不是的話是 null。 */
const bankLine = computed(() => (isNew.value ? bankLinePrefill(route.query) : null));

/** 開新單據時清空表單（從另一張單據頁換到 `/new` 時元件會被重用）；從銀行明細開的帶入日期、金額與匯款帳戶。 */
function resetForm(): void {
  Object.assign(form, blankForm());
  allocs.value = {};
  items.value = [];
  excessLabel.value = null;
  formError.value = null;
  const pre = bankLine.value;
  if (pre) {
    if (pre.date) form.doc_date = pre.date;
    if (pre.amount !== null) form.amount = yuan(pre.amount);
    if (pre.bank_account_id) {
      form.method = "bank";
      form.bank_account_id = pre.bank_account_id;
    }
  }
}

/** 只檢查必填與金額是整數；能不能沖、會不會超過，由後端判斷並回白話訊息。 */
function buildBody(): Record<string, unknown> | string {
  if (form.party_kind !== "none" && !form.party_id) return `請先選${props.cfg.partyLabel}。`;
  const amount = parseAmount(form.amount);
  if (amount === null || amount <= 0) return `請填${props.cfg.amountLabel}（整數元，例如 15,450）。`;
  const fee = parseAmount(form.fee);
  if (fee === null || fee < 0) return `${props.cfg.feeLabel}要填整數元，沒有就留白。`;
  if (!form.method) return "請選擇方式。";
  const allocations: { open_item_id: string; amount: number }[] = [];
  for (const [id, text] of Object.entries(allocs.value)) {
    const n = parseAmount(text);
    if (n === null || n <= 0) return "勾選的單據要填這次抵多少（整數元）。";
    allocations.push({ open_item_id: id, amount: n });
  }
  const body: Record<string, unknown> = {
    party_kind: form.party_kind === "none" ? null : form.party_kind,
    party_id: form.party_kind === "none" ? null : form.party_id,
    doc_date: form.doc_date,
    method: form.method,
    amount,
    fee,
    allocations,
  };
  if (form.method === "bank") {
    if (!form.bank_account_id) return "請選擇是哪個銀行帳戶。";
    body.bank_account_id = form.bank_account_id;
  }
  if (form.method === "check") {
    if (!form.check_no.trim() || !form.check_due_date) return "支票要填票號與到期日。";
    body.check_no = form.check_no.trim();
    body.check_due_date = form.check_due_date;
  }
  if (form.notes.trim()) body.notes = form.notes.trim();
  if (isNew.value && bankLine.value) body.bank_line_id = bankLine.value.bank_line_id;
  return body;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  formError.value = null;
  const body = buildBody();
  if (typeof body === "string") {
    formError.value = asApiError(null, body);
    return;
  }
  if (isNew.value) {
    const res = await store.run<{ result: string | null }>("POST", props.cfg.base, body, { localError: true });
    if (res === null) {
      formError.value = asApiError(store.lastError, store.error || "沒有存成功，請再試一次。");
      return;
    }
    if (!res.result) {
      formError.value = asApiError(null, "已送出，但沒有收到單據編號；請到清單確認。");
      return;
    }
    await router.push(`${props.cfg.path}/${encodeURIComponent(res.result)}`);
    return;
  }
  const d = doc.value;
  if (!d) return;
  const res = await store.run("PATCH", `${props.cfg.base}/${encodeURIComponent(d.id)}`, body, { localError: true, recordVersion: d.row_version });
  if (res === null) {
    formError.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  notice.value = "已儲存。";
  await load(d.id);
  if (doc.value) fillFrom(doc.value);
}

async function reload(): Promise<void> {
  if (isNew.value) {
    resetForm();
    return;
  }
  await load(docId.value);
  if (doc.value && editable.value) fillFrom(doc.value);
}

watch(docId, () => void reload());
watch(() => route.query.bank_line_id, () => {
  if (isNew.value) resetForm();
});
onMounted(() => {
  void reload();
  fetchMoneyOptions()
    .then((o) => {
      methods.value = o.money_methods;
      optionsFailed.value = o.money_methods.length === 0;
    })
    .catch(() => (optionsFailed.value = true));
  fetchBankAccounts()
    .then((r) => (banks.value = (r.items ?? []).filter((b) => !b.archived_at)))
    .catch(() => {
      banks.value = [];
      banksFailed.value = true;
    });
});

const showForm = computed(() => isNew.value || editable.value);
/** 這個畫面能選的對象種類；其他種類（例如通路）的單據修改時只顯示名稱，不換對象。 */
const pickable = computed(() => form.party_kind === "customer" || form.party_kind === "supplier");
const kindKnown = computed(() => props.cfg.partyKinds.some((k) => k.value === form.party_kind));
const noPartyText = computed(() => props.cfg.partyKinds.find((k) => k.value === "none")?.label ?? "");
const allocLink = (a: { doc_kind?: string | null; doc_id?: string | null }) => (a.doc_kind && a.doc_id ? docPath(a.doc_kind, a.doc_id) : null);
</script>

<template>
  <div class="ppage" :data-testid="`page-${cfg.testid}`">
    <PageHead v-if="isNew" :code="cfg.code" :title="`新增${cfg.title}`" :lead="cfg.lead" />
    <PlainError :error="loadError" :testid="`${cfg.testid}-load-error`" />
    <LoadingNote v-if="!isNew && !doc && !loadError" :testid="`${cfg.testid}-loading`" />

    <DocPage v-if="!isNew && doc" :doc="doc" :title="cfg.title" :busy="store.busy" @action="(verb) => run(verb, doc?.next_action?.label ?? verb)">
      <template #header>
        <dl class="money-dl" :data-testid="`${cfg.testid}-summary`">
          <dt>{{ cfg.partyLabel }}</dt>
          <dd>{{ doc.party_name ?? noPartyText }}</dd>
          <dt>日期</dt>
          <dd>{{ doc.doc_date }}</dd>
          <dt>方式</dt>
          <dd>
            {{ doc.method_label }}<template v-if="doc.bank_account_name">（{{ doc.bank_account_name }}）</template>
            <template v-if="doc.check_no"> · 票號 {{ doc.check_no }}，到期 {{ doc.check_due_date }}</template>
          </dd>
          <dt>{{ cfg.amountLabel }}</dt>
          <dd><span class="num">{{ yuan(doc.amount) }}</span> 元</dd>
          <template v-if="doc.fee">
            <dt>{{ cfg.feeLabel }}</dt>
            <dd><span class="num">{{ yuan(doc.fee) }}</span> 元</dd>
          </template>
        </dl>
        <p v-if="doc.excess_label" class="money-note" :data-testid="`${cfg.testid}-excess`">{{ doc.excess_label }}</p>
        <section v-if="!editable && doc.allocations?.length" class="ppage__section">
          <h2 class="ppage__section-title">{{ cfg.allocTitle }}</h2>
          <ul class="ppage__list">
            <li v-for="a in doc.allocations" :key="a.open_item_id" class="ppage__row">
              <RouterLink v-if="allocLink(a)" :to="allocLink(a)!" class="ppage__name">{{ a.doc_no ?? "單據" }}</RouterLink>
              <span v-else class="ppage__name">{{ a.doc_no ?? "單據" }}</span>
              <span class="ppage__meta"><span class="num">{{ yuan(a.amount) }}</span> 元</span>
            </li>
          </ul>
        </section>
        <p v-if="doc.notes" class="ppage__meta">{{ doc.notes }}</p>
        <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
        <PlainError :error="error" :testid="`${cfg.testid}-error`" />
        <MoneyDocActions :doc="doc" :secondary="secondary" :busy="store.busy" :run="run" />
      </template>
    </DocPage>

    <section v-if="showForm && (isNew || doc)" class="ppage__section">
      <h2 v-if="!isNew" class="ppage__section-title">修改</h2>
      <p v-if="bankLine" class="money-note" role="note" :data-testid="`${cfg.testid}-bank-line`">這張單是從銀行對帳的明細開的：日期、金額和銀行帳戶已經帶入。存檔並確認之後，那筆明細就算對上了。</p>
      <form class="money-form" novalidate :data-testid="`${cfg.testid}-form`" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">日期 *</span>
          <input v-model="form.doc_date" type="date" :data-testid="`${cfg.testid}-date`" />
        </label>
        <div class="field">
          <span class="field__label">{{ cfg.partyLabel }} *</span>
          <fieldset v-if="cfg.partyKinds.length > 1 && kindKnown" class="money-radios" :data-testid="`${cfg.testid}-party-kinds`">
            <legend class="sr-only">{{ cfg.partyLabel }}的種類</legend>
            <label v-for="k in cfg.partyKinds" :key="k.value">
              <input type="radio" :checked="form.party_kind === k.value" :data-testid="`${cfg.testid}-party-kind-${k.value}`" @change="onPartyKind(k.value)" />
              {{ k.label }}
            </label>
          </fieldset>
          <span v-if="!kindKnown" class="ppage__meta" :data-testid="`${cfg.testid}-party-fixed`">{{ form.party_name }}</span>
          <PartyPicker
            v-else-if="pickable"
            v-model="form.party_id"
            :kind="form.party_kind as 'customer' | 'supplier'"
            :kinds="[form.party_kind as 'customer' | 'supplier']"
            :saved-label="form.party_name"
            :testid="`${cfg.testid}-party`"
            @pick="onPartyPick"
          />
        </div>
        <label class="field">
          <span class="field__label">{{ cfg.amountLabel }} *</span>
          <input v-model="form.amount" type="text" inputmode="numeric" :data-testid="`${cfg.testid}-amount`" @change="suggest()" />
        </label>
        <label class="field">
          <span class="field__label">{{ cfg.feeLabel }}</span>
          <input v-model="form.fee" type="text" inputmode="numeric" :data-testid="`${cfg.testid}-fee`" @change="suggest()" />
        </label>
        <fieldset class="money-radios money-form__wide" :data-testid="`${cfg.testid}-methods`">
          <legend>方式 *</legend>
          <label v-for="m in methods" :key="m.value">
            <input v-model="form.method" type="radio" :value="m.value" :data-testid="`${cfg.testid}-method-${m.value}`" @change="suggest()" />
            {{ m.label }}
          </label>
          <span v-if="optionsFailed" class="ppage__error" role="alert">讀不到可以選的方式，請重新整理頁面。</span>
        </fieldset>
        <label v-if="form.method === 'bank'" class="field">
          <span class="field__label">銀行帳戶 *</span>
          <select v-model="form.bank_account_id" :data-testid="`${cfg.testid}-bank`">
            <option value="">（請選擇）</option>
            <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
          </select>
          <span v-if="banksFailed" class="field__hint" role="alert" :data-testid="`${cfg.testid}-banks-failed`">讀不到銀行帳戶清單，請確認權限或稍後再試。</span>
        </label>
        <template v-if="form.method === 'check'">
          <label class="field">
            <span class="field__label">票號 *</span>
            <input v-model="form.check_no" type="text" maxlength="30" :data-testid="`${cfg.testid}-check-no`" />
          </label>
          <label class="field">
            <span class="field__label">到期日 *</span>
            <input v-model="form.check_due_date" type="date" :data-testid="`${cfg.testid}-check-due`" />
          </label>
        </template>
        <AllocationList v-if="party" :model-value="allocs" :items="items" :title="cfg.allocTitle" @update:model-value="onAllocs" />
        <p v-if="excessLabel" class="money-note money-form__wide" role="status" :data-testid="`${cfg.testid}-excess-note`">{{ excessLabel }}</p>
        <label class="field money-form__wide">
          <span class="field__label">備註</span>
          <input v-model="form.notes" type="text" maxlength="200" :data-testid="`${cfg.testid}-notes`" />
        </label>
        <div class="money-form__wide">
          <PlainError :error="formError" :testid="`${cfg.testid}-form-error`" />
        </div>
        <div class="money-form__submit">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" :data-testid="`${cfg.testid}-save`">{{ isNew ? "存檔" : "儲存修改" }}</button>
        </div>
      </form>
    </section>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
<style scoped>
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
