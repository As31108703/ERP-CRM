<script setup lang="ts">
import { computed, nextTick, onMounted, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import { dayText, errorText, get, money, PLATFORM_API, write, type BillsPage, type Option, type PlatformBill } from "../platformApi";

/**
 * 帳單（`bills.manage`：帳務人員、管理員）：所有公司的帳單，開立時間新到舊、每頁 50 張。
 * - 依狀態篩選（選項照登後端）；從公司詳情進來時只看那家公司（`?company_id=`），並可開立下一期帳單；
 * - 待付款的帳單可以登記收款（填收款參考）或作廢（填原因，作廢後照登後端給的處理提示）。
 * 登記收款與作廢是敏感操作，後端要求重新輸入驗證碼時開重新驗證對話框，通過後重送一次。
 */
const route = useRoute();
const router = useRouter();

const items = shallowRef<PlatformBill[]>([]);
const statusOptions = shallowRef<Option[]>([]);
const nextCursor = ref<string | null>(null);
const status = ref("");
const loading = ref(false);
const loadError = ref("");
const done = ref("");
const hint = ref("");
const resultEl = ref<HTMLElement | null>(null);

const companyId = computed(() => (typeof route.query.company_id === "string" ? route.query.company_id : ""));
const companyName = computed(() => items.value.find((b) => b.company_id === companyId.value)?.company_name ?? "");

/** 最新一次讀取的序號：篩選改了又改時，只採用最後一次的結果。 */
let seq = 0;

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = "";
  try {
    const page = await get<BillsPage>(PLATFORM_API.bills, {
      company_id: companyId.value,
      status: status.value,
      cursor: more ? nextCursor.value : null,
    });
    if (mine !== seq) return;
    items.value = more ? [...items.value, ...page.items] : page.items;
    nextCursor.value = page.next_cursor;
    statusOptions.value = page.status_options;
  } catch (err) {
    if (mine === seq) loadError.value = errorText(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}
onMounted(() => load());
watch(companyId, () => load());

function clearCompany(): void {
  void router.replace({ name: "bills" });
}

async function announce(text: string, extra = ""): Promise<void> {
  done.value = text;
  hint.value = extra;
  await load();
  await nextTick();
  resultEl.value?.focus();
}

// ── 開立 ──
const issuing = ref(false);
const issueError = ref("");
async function issue(): Promise<void> {
  if (issuing.value || !companyId.value) return;
  issuing.value = true;
  issueError.value = "";
  done.value = "";
  hint.value = "";
  try {
    await write("POST", PLATFORM_API.issueBill, { company_id: companyId.value });
    await announce("已排入開立下一期帳單，幾分鐘內會出現在清單上。");
  } catch (err) {
    issueError.value = errorText(err);
  } finally {
    issuing.value = false;
  }
}

// ── 登記收款、作廢 ──
type Action = "mark-paid" | "void";
const target = shallowRef<PlatformBill | null>(null);
const action = ref<Action | null>(null);
const text = ref("");
const busy = ref(false);
const error = ref("");
const formId = "pf-bill-action";

function open(bill: PlatformBill, next: Action): void {
  target.value = bill;
  action.value = next;
  text.value = "";
  error.value = "";
  done.value = "";
  hint.value = "";
}

function close(): void {
  if (!busy.value) action.value = null;
}

async function submit(): Promise<void> {
  const bill = target.value;
  const kind = action.value;
  if (!bill || !kind || busy.value) return;
  const value = text.value.trim();
  if (!value) {
    error.value = kind === "mark-paid" ? "請填收款參考（例如匯款帳號後五碼）。" : "請填作廢原因。";
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    const res = await write<{ bill_id: string; hint?: string }>(
      "POST",
      PLATFORM_API.billAction(bill.id, kind),
      kind === "mark-paid" ? { payment_ref: value } : { reason: value },
    );
    action.value = null;
    await announce(kind === "mark-paid" ? "已登記收款。" : "已作廢帳單。", res.result?.hint ?? "");
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-bills">
    <PageHead code="PLATFORM · BILLS" title="帳單" lead="開立、登記收款與作廢各公司的帳單。" />
    <div class="pf-filters">
      <label class="field">
        <span class="field__label">狀態</span>
        <select v-model="status" data-testid="bills-status" @change="load()">
          <option value="">全部</option>
          <option v-for="o in statusOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
    </div>

    <section v-if="companyId" class="pf-section" data-testid="bills-company">
      <div class="pf-section__head">
        <p class="pf-lead">
          只看
          <RouterLink :to="{ name: 'company', params: { id: companyId } }">{{ companyName || "這家公司" }}</RouterLink>
          的帳單
        </p>
        <button type="button" class="btn btn--sm btn--ghost" data-testid="bills-all" @click="clearCompany">看全部公司</button>
      </div>
      <div class="pf-actions">
        <button type="button" class="btn" :disabled="issuing" data-testid="bills-issue" @click="issue">
          {{ issuing ? "處理中…" : "開立下一期帳單" }}
        </button>
      </div>
      <p v-if="issueError" class="pf-error" role="alert" data-testid="bills-issue-error">{{ issueError }}</p>
    </section>

    <p v-if="loadError" class="pf-error" role="alert" data-testid="bills-error">{{ loadError }}</p>
    <div ref="resultEl" tabindex="-1" class="pf-result">
      <p v-if="done" class="pf-ok" role="status" data-testid="bills-done">{{ done }}</p>
      <p v-if="hint" class="pf-warn" role="status" data-testid="bills-hint">{{ hint }}</p>
    </div>

    <section class="pf-section">
      <p v-if="!loading && !loadError && items.length === 0" class="pf-empty" data-testid="bills-empty">沒有符合的帳單。</p>
      <table v-else-if="items.length" class="pf-table" data-testid="bills-table">
        <caption class="sr-only">帳單清單</caption>
        <thead>
          <tr>
            <th scope="col">公司</th>
            <th scope="col">期間</th>
            <th scope="col">方案</th>
            <th scope="col">金額（含稅）</th>
            <th scope="col">狀態</th>
            <th scope="col">繳費期限</th>
            <th scope="col">收款與發票</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="b in items" :key="b.id" :data-testid="`bill-row-${b.id}`">
            <td data-label="公司">
              <RouterLink :to="{ name: 'company', params: { id: b.company_id } }">{{ b.company_name ?? "—" }}</RouterLink>
            </td>
            <td data-label="期間">{{ dayText(b.period_start) }} 到 {{ dayText(b.period_end) }}</td>
            <td data-label="方案">{{ b.plan_name ?? b.plan_code }}</td>
            <td data-label="金額（含稅）" class="pf-num">{{ money(b.total) }}</td>
            <td data-label="狀態">{{ b.status_label }}</td>
            <td data-label="繳費期限">{{ dayText(b.due_date) }}</td>
            <td data-label="收款與發票">
              <span v-if="b.payment_ref">收款參考 {{ b.payment_ref }}</span>
              <span v-if="b.einvoice_no" class="num"> 發票 {{ b.einvoice_no }}</span>
              <span v-if="b.voided_reason">作廢原因：{{ b.voided_reason }}</span>
              <span v-if="!b.payment_ref && !b.einvoice_no && !b.voided_reason">—</span>
            </td>
            <td data-label="操作">
              <div v-if="b.status === 'open'" class="pf-actions">
                <button type="button" class="btn btn--sm" :data-testid="`bill-pay-${b.id}`" @click="open(b, 'mark-paid')">登記收款</button>
                <button type="button" class="btn btn--sm btn--danger" :data-testid="`bill-void-${b.id}`" @click="open(b, 'void')">作廢</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
      <button v-if="nextCursor" type="button" class="btn pf-more" :disabled="loading" data-testid="bills-more" @click="load(true)">
        {{ loading ? "讀取中…" : "載入更多" }}
      </button>
    </section>

    <Dialog :open="action !== null" :title="action === 'void' ? '作廢帳單' : '登記收款'" @close="close">
      <form :id="formId" class="pf-form" novalidate data-testid="bill-action-form" @submit.prevent="submit">
        <p v-if="target" class="pf-lead">
          {{ target.company_name ?? "" }}・{{ dayText(target.period_start) }} 到 {{ dayText(target.period_end) }}・{{ money(target.total) }}
        </p>
        <label class="field">
          <span class="field__label">{{ action === "void" ? "作廢原因" : "收款參考" }}</span>
          <input v-model="text" type="text" maxlength="200" required data-testid="bill-action-text" />
          <span class="field__hint">
            {{ action === "void" ? "作廢後不能復原；營運公司那邊的單據要另外依一般流程處理。" : "例如匯款帳號後五碼。登記後效果與自動沖帳相同。" }}
          </span>
        </label>
        <p v-if="error" class="pf-error" role="alert" data-testid="bill-action-error">{{ error }}</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="close">取消</button>
        <button
          type="submit"
          class="btn"
          :class="action === 'void' ? 'btn--danger' : 'btn--primary'"
          :form="formId"
          :disabled="busy"
          data-testid="bill-action-submit"
        >
          {{ busy ? "處理中…" : action === "void" ? "作廢" : "登記收款" }}
        </button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.pf-result {
  display: grid;
  gap: 8px;
  outline: none;
}
.pf-result:empty {
  display: none;
}
</style>
