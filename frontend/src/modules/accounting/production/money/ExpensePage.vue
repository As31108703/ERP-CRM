<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../../api/client";
import type { BankAccountOut, ExpenseCategory, ExpenseOut } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import PageHead from "../../../shared/PageHead.vue";
import DocPage from "../../../shared/production/DocPage.vue";
import { type AccOption, asApiError, fetchBankAccounts } from "../components/accountingApi";
import PartyPicker from "../components/PartyPicker.vue";
import PlainError from "../components/PlainError.vue";
import LoadingNote from "../components/LoadingNote.vue";
import { bankLinePrefill } from "../components/reconApi";
import { parseAmount, todayTaipei, yuan } from "../components/voucherApi";
import AttachmentInput from "./AttachmentInput.vue";
import MoneyDocActions from "./MoneyDocActions.vue";
import { fetchCategories, fetchMoneyOptions, type InvoiceFormatOption, MONEY_API, openAttachment } from "./moneyApi";
import { useMoneyDoc } from "./useMoneyDoc";
import "./money.css";

/**
 * 費用登錄：選類別（後端的類別清單，最近用過的在最上面）、填金額；有統一發票才填發票號碼、賣方統編與發票種類；
 * 已經付了選從哪個帳戶付，還沒付選付給誰（可以不選）。發票或收據可以直接拍照上傳。
 * 類別或單據的 `hint`（例如製造費用會分攤到工單成本）原樣顯示。
 */
const BASE = MONEY_API.expenses;
const PATH = "/erp/money/expenses";
const CASH = "cash";

const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
const docId = computed(() => String(route.params.id ?? ""));
const isNew = computed(() => docId.value === "new");
const { doc, loadError, error, notice, load, run, editable, secondary } = useMoneyDoc<ExpenseOut>(BASE);

const categories = shallowRef<ExpenseCategory[]>([]);
const categoriesError = ref<ApiError | null>(null);
const invoiceFormats = shallowRef<InvoiceFormatOption[]>([]);
const deductionCodes = shallowRef<AccOption[]>([]);
const banks = shallowRef<BankAccountOut[]>([]);
const banksFailed = ref(false);

const blankForm = () => ({
  doc_date: todayTaipei(),
  account_id: "",
  description: "",
  amount: "",
  has_invoice: false,
  invoice_format: "",
  /** 發票日期（空白時後端用費用日期）。 */
  invoice_date: "",
  /** 金額含稅（只有後端說可以勾的發票種類才顯示，Ruling T19-m4）。 */
  amount_includes_tax: false,
  /** 發票能不能扣抵（後端選項的值；預設是選項的第一個）。 */
  deduction_code: deductionCodes.value[0]?.value ?? "",
  invoice_no: "",
  seller_tax_id: "",
  paid: true,
  /** 付款帳戶：銀行帳戶 id，或 `cash`。 */
  pay_from: "",
  supplier_id: null as string | null,
  supplier_name: null as string | null,
  attachment_ids: [] as string[],
});
const form = reactive(blankForm());
const formError = ref<ApiError | null>(null);
/** 讀進來的單據附件（修改時顯示已上傳的檔案）。 */
const savedAttachments = computed(() => (isNew.value ? [] : (doc.value?.attachments ?? [])));

const category = computed(() => categories.value.find((c) => c.account_id === form.account_id) ?? null);
/** 目前選的發票種類（後端的選項）；網址或舊資料帶來不認得的值時是 null。 */
const formatOption = computed(() => invoiceFormats.value.find((o) => o.value === form.invoice_format) ?? null);

/** 使用者換發票種類時，「金額含稅」改成後端給的預設（只在能勾的種類）。 */
function onFormatChange(): void {
  const o = formatOption.value;
  form.amount_includes_tax = Boolean(o?.tax_included_label && o.tax_included_default);
}

function fillFrom(d: ExpenseOut): void {
  form.doc_date = d.doc_date;
  form.account_id = d.account_id;
  form.description = d.description ?? "";
  form.amount = yuan(d.amount);
  form.has_invoice = d.evidence === "invoice";
  form.invoice_format = d.invoice_format ?? "";
  form.invoice_date = d.invoice_date ?? "";
  form.amount_includes_tax = d.amount_includes_tax === true;
  form.deduction_code = d.deduction_code ?? deductionCodes.value[0]?.value ?? "";
  form.invoice_no = d.invoice_no ?? "";
  form.seller_tax_id = d.seller_tax_id ?? "";
  form.paid = d.paid === "paid";
  form.pay_from = d.pay_from === CASH ? CASH : (d.bank_account_id ?? "");
  form.supplier_id = d.supplier_id;
  form.supplier_name = d.supplier_name ?? null;
  form.attachment_ids = (d.attachments ?? []).map((a) => a.id);
}

/** 只檢查必填與金額是整數；類別能不能用、發票號碼格式等由後端判斷並回白話訊息。 */
function buildBody(): Record<string, unknown> | string {
  if (!form.account_id) return "請選擇費用類別。";
  if (!form.description.trim()) return "請簡單說明這筆花在什麼地方。";
  const amount = parseAmount(form.amount);
  if (amount === null || amount <= 0) return "請填金額（含稅，整數元，例如 21,000）。";
  const body: Record<string, unknown> = {
    doc_date: form.doc_date,
    account_id: form.account_id,
    description: form.description.trim(),
    amount,
    evidence: form.has_invoice ? "invoice" : "receipt",
    paid: form.paid ? "paid" : "unpaid",
    attachment_ids: form.attachment_ids,
  };
  if (isNew.value && bankLine.value) body.bank_line_id = bankLine.value.bank_line_id;
  if (isNew.value && importRow.value) body.import_row_id = importRow.value.import_row_id;
  if (form.has_invoice) {
    if (!form.invoice_no.trim()) return "請填發票號碼。";
    if (!form.seller_tax_id.trim()) return "請填賣方統一編號（發票上「賣方」的 8 碼）。";
    // 只送後端選項裡有的種類（網址帶來不認得的值時當作還沒選，T22 R-m1）
    const fmt = formatOption.value;
    if (!fmt) return "請選擇發票是哪一種。";
    body.invoice_no = form.invoice_no.trim();
    body.seller_tax_id = form.seller_tax_id.trim();
    body.invoice_format = fmt.value;
    if (form.invoice_date) body.invoice_date = form.invoice_date;
    if (fmt.tax_included_label) body.amount_includes_tax = form.amount_includes_tax;
    const deduction = form.deduction_code || deductionCodes.value[0]?.value;
    if (deduction) body.deduction_code = deduction;
  }
  if (form.paid) {
    if (!form.pay_from) return "請選擇從哪個帳戶付的。";
    if (form.pay_from === CASH) body.pay_from = CASH;
    else {
      body.pay_from = "bank";
      body.bank_account_id = form.pay_from;
    }
  } else if (form.supplier_id) {
    body.supplier_id = form.supplier_id;
  }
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
    const res = await store.run<{ result: string | null }>("POST", BASE, body, { localError: true });
    if (res === null) {
      formError.value = asApiError(store.lastError, store.error || "沒有存成功，請再試一次。");
      return;
    }
    if (!res.result) {
      formError.value = asApiError(null, "已送出，但沒有收到單據編號；請到清單確認。");
      return;
    }
    await router.push(`${PATH}/${encodeURIComponent(res.result)}`);
    return;
  }
  const d = doc.value;
  if (!d) return;
  const res = await store.run("PATCH", `${BASE}/${encodeURIComponent(d.id)}`, body, { localError: true, recordVersion: d.row_version });
  if (res === null) {
    formError.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  notice.value = "已儲存。";
  await load(d.id);
  if (doc.value) fillFrom(doc.value);
}

/** 從銀行對帳明細開的新費用（query 帶 `bank_line_id`、日期、金額、帳戶）；不是的話是 null。 */
const bankLine = computed(() => (isNew.value ? bankLinePrefill(route.query) : null));

/**
 * 從進項發票核對開的新費用（「記為費用」，網址由後端組好：`import_row_id`、發票日期、含稅金額、發票號碼、賣方統編、發票種類）；
 * 不是的話是 null。費用過帳時後端以 `import_row_id` 連回那一列。
 */
const importRow = computed(() => {
  if (!isNew.value) return null;
  const one = (v: unknown): string => {
    const x = Array.isArray(v) ? v[0] : v;
    return typeof x === "string" ? x.trim() : "";
  };
  const id = one(route.query.import_row_id);
  if (!id) return null;
  const amount = one(route.query.amount);
  const date = one(route.query.date);
  return {
    import_row_id: id,
    date: /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : null,
    amount: /^\d+$/.test(amount) ? Number(amount) : null,
    invoice_no: one(route.query.invoice_no),
    seller_tax_id: one(route.query.seller_tax_id),
    invoice_format: one(route.query.invoice_format),
  };
});

/** 開新單據時清空表單（從另一張單據頁換到 `/new` 時元件會被重用）；從銀行明細開的帶入日期、金額與付款帳戶。 */
function resetForm(): void {
  Object.assign(form, blankForm());
  formError.value = null;
  const inv = importRow.value;
  if (inv) {
    if (inv.date) form.doc_date = inv.date;
    if (inv.amount !== null) form.amount = yuan(inv.amount);
    form.has_invoice = true;
    form.invoice_no = inv.invoice_no;
    form.seller_tax_id = inv.seller_tax_id;
    if (inv.invoice_format) {
      form.invoice_format = inv.invoice_format;
      onFormatChange();
    }
  }
  const pre = bankLine.value;
  if (pre) {
    if (pre.date) form.doc_date = pre.date;
    if (pre.amount !== null) form.amount = yuan(pre.amount);
    if (pre.bank_account_id) {
      form.paid = true;
      form.pay_from = pre.bank_account_id;
    }
  }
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
// 只在預先帶入的來源換了才重設（比對字串，`route.query` 換成新物件但這兩個值沒變時不重設）
watch(() => `${route.query.bank_line_id ?? ""}|${route.query.import_row_id ?? ""}`, () => {
  if (isNew.value) resetForm();
});
onMounted(() => {
  void reload();
  fetchCategories()
    .then((c) => (categories.value = c))
    .catch((err) => (categoriesError.value = asApiError(err, "讀不到費用類別，請稍後再試。")));
  fetchMoneyOptions()
    .then((o) => {
      invoiceFormats.value = o.invoice_formats;
      // 網址帶來不認得的發票種類：清掉，讓使用者自己選（T22 R-m1）
      if (form.invoice_format && !formatOption.value) form.invoice_format = "";
      else if (isNew.value && importRow.value) onFormatChange();
      deductionCodes.value = o.deduction_codes;
      if (!form.deduction_code) form.deduction_code = o.deduction_codes[0]?.value ?? "";
    })
    .catch(() => {
      invoiceFormats.value = [];
      deductionCodes.value = [];
    });
  fetchBankAccounts()
    .then((r) => (banks.value = (r.items ?? []).filter((b) => !b.archived_at)))
    .catch(() => {
      banks.value = [];
      banksFailed.value = true;
    });
});

/** 瀏覽器擋住新分頁時的附件網址（畫面顯示連結讓使用者自己點開）；換掉或離開頁面時釋放。 */
const blockedAttachment = ref<string | null>(null);
function setBlockedAttachment(url: string | null): void {
  if (blockedAttachment.value) URL.revokeObjectURL(blockedAttachment.value);
  blockedAttachment.value = url;
}
onBeforeUnmount(() => setBlockedAttachment(null));

function showAttachment(id: string): void {
  error.value = null;
  setBlockedAttachment(null);
  openAttachment(id)
    .then(setBlockedAttachment)
    .catch((err) => (error.value = asApiError(err, "打不開這個附件，請稍後再試。")));
}

const showForm = computed(() => isNew.value || editable.value);
const optionText = (c: ExpenseCategory) => (c.explanation ? `${c.label}：${c.explanation}` : c.label);
</script>

<template>
  <div class="ppage" data-testid="page-expense">
    <PageHead v-if="isNew" code="EX" title="新增費用" lead="選類別、填金額就好；有發票的話拍張照片一起存。" />
    <PlainError :error="loadError" testid="expense-load-error" />
    <LoadingNote v-if="!isNew && !doc && !loadError" testid="expense-loading" />

    <DocPage v-if="!isNew && doc" :doc="doc" title="費用" :busy="store.busy" @action="(verb) => run(verb, doc?.next_action?.label ?? verb)">
      <template #header>
        <dl class="money-dl" data-testid="expense-summary">
          <dt>類別</dt>
          <dd>{{ doc.category_label }}</dd>
          <dt>日期</dt>
          <dd>{{ doc.doc_date }}</dd>
          <dt>說明</dt>
          <dd>{{ doc.description }}</dd>
          <dt>金額（含稅）</dt>
          <dd><span class="num">{{ yuan(doc.amount) }}</span> 元</dd>
          <template v-if="doc.invoice_no">
            <dt>發票</dt>
            <dd>{{ doc.invoice_no }}<template v-if="doc.invoice_format_label">（{{ doc.invoice_format_label }}）</template><template v-if="doc.seller_tax_id"> · 賣方 {{ doc.seller_tax_id }}</template><template v-if="doc.deduction_label"> · {{ doc.deduction_label }}</template></dd>
          </template>
          <dt>付款</dt>
          <dd>{{ doc.payment_label }}</dd>
        </dl>
        <p v-if="doc.hint" class="money-note" data-testid="expense-doc-hint">{{ doc.hint }}</p>
        <ul v-if="!editable && doc.attachments?.length" class="ppage__list" data-testid="expense-attachments">
          <li v-for="a in doc.attachments" :key="a.id" class="ppage__row">
            <button type="button" class="btn btn--sm btn--ghost" :data-testid="`expense-attachment-${a.id}`" @click="showAttachment(a.id)">{{ a.file_name }}</button>
          </li>
        </ul>
        <p v-if="blockedAttachment" class="ppage__meta" role="status" data-testid="expense-attachment-blocked">
          瀏覽器擋住了新分頁。<a :href="blockedAttachment" target="_blank" rel="noopener" data-testid="expense-attachment-link">按這裡打開附件</a>
        </p>
        <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>
        <PlainError :error="error" testid="expense-error" />
        <MoneyDocActions :doc="doc" :secondary="secondary" :busy="store.busy" :run="run" />
      </template>
    </DocPage>

    <section v-if="showForm && (isNew || doc)" class="ppage__section">
      <h2 v-if="!isNew" class="ppage__section-title">修改</h2>
      <p v-if="bankLine" class="money-note" role="note" data-testid="expense-bank-line">這筆費用是從銀行對帳的明細開的：日期、金額和付款帳戶已經帶入。存檔並確認之後，那筆明細就算對上了。</p>
      <form class="money-form" novalidate data-testid="expense-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">日期 *</span>
          <input v-model="form.doc_date" type="date" data-testid="expense-date" />
        </label>
        <label class="field">
          <span class="field__label">類別 *</span>
          <select v-model="form.account_id" data-testid="expense-category">
            <option value="">（請選擇）</option>
            <option v-for="c in categories" :key="c.account_id" :value="c.account_id" :title="c.explanation ?? undefined">{{ optionText(c) }}</option>
          </select>
        </label>
        <PlainError :error="categoriesError" testid="expense-categories-error" />
        <p v-if="category?.hint" class="money-note money-form__wide" role="note" data-testid="expense-hint">{{ category.hint }}</p>
        <label class="field money-form__wide">
          <span class="field__label">說明 *</span>
          <input v-model="form.description" type="text" maxlength="200" placeholder="例如：11 月店面房租" data-testid="expense-description" />
        </label>
        <label class="field">
          <span class="field__label">金額（含稅，元）*</span>
          <input v-model="form.amount" type="text" inputmode="numeric" data-testid="expense-amount" />
        </label>
        <label class="ppage__check money-form__wide">
          <input v-model="form.has_invoice" type="checkbox" data-testid="expense-has-invoice" />
          有統一發票
        </label>
        <template v-if="form.has_invoice">
          <label class="field">
            <span class="field__label">發票號碼 *</span>
            <input v-model="form.invoice_no" type="text" maxlength="10" autocapitalize="characters" placeholder="AB12345678" data-testid="expense-invoice-no" />
          </label>
          <label class="field">
            <span class="field__label">賣方統一編號 *</span>
            <input v-model="form.seller_tax_id" type="text" inputmode="numeric" maxlength="8" data-testid="expense-seller-tax-id" />
          </label>
          <label class="field money-form__wide">
            <span class="field__label">發票是哪一種 *</span>
            <select v-model="form.invoice_format" data-testid="expense-invoice-format" @change="onFormatChange">
              <option value="">（請選擇）</option>
              <option v-for="o in invoiceFormats" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label v-if="formatOption?.tax_included_label" class="ppage__check money-form__wide">
            <input v-model="form.amount_includes_tax" type="checkbox" data-testid="expense-tax-included" />
            {{ formatOption.tax_included_label }}
          </label>
          <label class="field">
            <span class="field__label">發票日期</span>
            <input v-model="form.invoice_date" type="date" data-testid="expense-invoice-date" />
            <span class="field__hint">和費用日期不同時才要填，例如上個月的發票這個月才付。</span>
          </label>
          <label v-if="deductionCodes.length" class="field money-form__wide">
            <span class="field__label">稅額能不能扣抵</span>
            <select v-model="form.deduction_code" data-testid="expense-deduction">
              <option v-for="o in deductionCodes" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
        </template>
        <fieldset class="money-radios money-form__wide" data-testid="expense-paid">
          <legend>付了沒</legend>
          <label><input v-model="form.paid" type="radio" :value="true" data-testid="expense-paid-yes" /> 已經付了</label>
          <label><input v-model="form.paid" type="radio" :value="false" data-testid="expense-paid-no" /> 還沒付</label>
        </fieldset>
        <label v-if="form.paid" class="field">
          <span class="field__label">已從哪個帳戶付 *</span>
          <select v-model="form.pay_from" data-testid="expense-pay-from">
            <option value="">（請選擇）</option>
            <option :value="CASH">現金</option>
            <option v-for="b in banks" :key="b.id" :value="b.id">{{ b.display_name }}</option>
          </select>
          <span v-if="banksFailed" class="field__hint" role="alert" data-testid="expense-banks-failed">讀不到銀行帳戶清單，目前只能選現金；請確認權限或稍後再試。</span>
        </label>
        <div v-else class="field">
          <span class="field__label">還沒付，付給誰</span>
          <PartyPicker v-model="form.supplier_id" kind="supplier" :kinds="['supplier']" :saved-label="form.supplier_name" testid="expense-supplier" />
          <span class="field__hint">不是供應商（例如房東、臨時工）可以不選。</span>
        </div>
        <AttachmentInput :key="isNew ? 'new' : (doc?.id ?? 'new')" v-model="form.attachment_ids" :saved="savedAttachments" />
        <div class="money-form__wide">
          <PlainError :error="formError" testid="expense-form-error" />
        </div>
        <div class="money-form__submit">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="expense-save">{{ isNew ? "存檔" : "儲存修改" }}</button>
        </div>
      </form>
    </section>
  </div>
</template>

<style scoped src="../../../company/prod.css"></style>
