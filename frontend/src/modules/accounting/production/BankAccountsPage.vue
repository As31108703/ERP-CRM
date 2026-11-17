<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef, watch } from "vue";
import type { ApiError } from "../../../api/client";
import type { BankAccountOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { ACC_API, asApiError, fetchBankAccounts } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { invalidateChart } from "./components/useChart";

/**
 * 公司的銀行帳戶：收款、付款與銀行對帳都從這裡選帳戶。帳號照存摺上的寫法輸入即可，
 * 原字串送給後端，由後端只留數字並檢查；錯誤顯示後端訊息原文。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const canEdit = computed(() => can("accounting:settings"));

const items = shallowRef<BankAccountOut[]>([]);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const showArchived = ref(false);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  try {
    items.value = (await fetchBankAccounts(showArchived.value)).items ?? [];
  } catch (err) {
    loadError.value = asApiError(err, "讀不到銀行帳戶，請稍後再試。");
  } finally {
    loading.value = false;
  }
}
onMounted(() => void load());
watch(showArchived, () => void load());

const editing = ref<BankAccountOut | null>(null);
const creating = ref(false);
const v = reactive({ bank_code: "", branch_code: "", account_no: "", display_name: "" });

function open(row: BankAccountOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = null;
  notice.value = "";
  v.bank_code = row?.bank_code ?? "";
  v.branch_code = row?.branch_code ?? "";
  v.account_no = row?.account_no ?? "";
  v.display_name = row?.display_name ?? "";
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const row = editing.value;
  if (!v.display_name.trim()) {
    error.value = asApiError(null, "請填寫帳戶名稱，例如「臺北富邦活存」。");
    return;
  }
  let body: Record<string, unknown>;
  if (row) {
    body = { display_name: v.display_name.trim(), branch_code: v.branch_code.trim() || null };
  } else {
    if (!v.bank_code.trim() || !v.account_no.trim()) {
      error.value = asApiError(null, "請填寫銀行代號與帳號。");
      return;
    }
    // 帳號原字串送出（含橫線或空白也可以），由後端只留數字並檢查長度
    body = { bank_code: v.bank_code.trim(), account_no: v.account_no, display_name: v.display_name.trim() };
    if (v.branch_code.trim()) body.branch_code = v.branch_code.trim();
  }
  const res = row
    ? await store.run("PATCH", ACC_API.bankAccount(row.id), body, { localError: true, recordVersion: row.row_version })
    : await store.run("POST", ACC_API.bankAccounts, body, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  invalidateChart();
  notice.value = row ? "已儲存。" : `已新增「${v.display_name.trim()}」，科目表的銀行存款底下也多了一個同名的科目。`;
  close();
  await load();
}

/** 封存不能復原，先在列上確認一次才送出。 */
const confirmArchive = ref<string | null>(null);
async function archive(row: BankAccountOut): Promise<void> {
  confirmArchive.value = null;
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", ACC_API.archiveBankAccount(row.id), {}, { localError: true, recordVersion: row.row_version });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有封存成功，請再試一次。");
    return;
  }
  invalidateChart();
  notice.value = `已封存「${row.display_name}」。`;
  await load();
}
</script>

<template>
  <div class="ppage" data-testid="page-acc-bank-accounts">
    <PageHead code="BANK" title="銀行帳戶" lead="公司收付款用的銀行帳戶。收款、付款與銀行對帳時都從這裡選帳戶。">
      <button v-if="canEdit" type="button" class="btn btn--primary" data-testid="bank-create" @click="open(null)">新增銀行帳戶</button>
    </PageHead>

    <p v-if="notice" class="acc-notice" role="status" data-testid="bank-notice">{{ notice }}</p>

    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改銀行帳戶" : "新增銀行帳戶" }}</h2>
      <p v-if="!editing" class="ppage__lead" data-testid="bank-explain">
        儲存後，系統會在科目表的「銀行存款」底下自動建立一個同名的科目（例如 1113-01），之後收付款選這個帳戶就會記到那裡，不用自己找科目。
      </p>
      <form class="ppage__form" novalidate data-testid="bank-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">帳戶名稱 *</span>
          <input v-model="v.display_name" type="text" maxlength="60" placeholder="例如：臺北富邦活存" data-testid="bank-field-display_name" />
        </label>
        <label class="field">
          <span class="field__label">銀行代號 *</span>
          <input
            v-model="v.bank_code"
            type="text"
            inputmode="numeric"
            placeholder="例如 012"
            :disabled="editing !== null"
            data-testid="bank-field-bank_code"
          />
        </label>
        <label class="field">
          <span class="field__label">分行代號</span>
          <input v-model="v.branch_code" type="text" inputmode="numeric" placeholder="不知道可以不填" data-testid="bank-field-branch_code" />
        </label>
        <label class="field">
          <span class="field__label">帳號 *</span>
          <input
            v-model="v.account_no"
            type="text"
            inputmode="numeric"
            autocomplete="off"
            :disabled="editing !== null"
            data-testid="bank-field-account_no"
          />
          <span class="field__hint" data-testid="bank-account-hint">照存摺上的寫法輸入就好，橫線和空白會自動去掉；格式不對時系統會告訴你哪裡要改。</span>
          <span v-if="editing" class="field__hint">銀行代號與帳號建立後不能更改；換了帳戶請新增一個，舊的封存。</span>
        </label>
        <PlainError :error="error" testid="bank-error" />
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="bank-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <PlainError v-else :error="error" testid="bank-error" />

    <section class="ppage__section">
      <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已封存</label>
      <PlainError :error="loadError" testid="bank-load-error" />
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有銀行帳戶。收付款會用到，建議先新增。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" :data-testid="`bank-row-${r.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.display_name }}</span>
            <span class="ppage__meta">
              銀行 {{ r.bank_code }}<template v-if="r.branch_code"> · 分行 {{ r.branch_code }}</template> · 帳號
              <span class="num">{{ r.account_no }}</span>
              <template v-if="r.account_code"> · 記在 {{ r.account_code }}</template>
              <template v-if="r.archived_at"> · 已封存</template>
            </span>
          </div>
          <div v-if="canEdit && !r.archived_at" class="ppage__actions">
            <button type="button" class="btn btn--sm" :data-testid="`bank-edit-${r.id}`" @click="open(r)">修改</button>
            <template v-if="confirmArchive === r.id">
              <span class="acc-confirm">封存後不能復原，確定嗎？</span>
              <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`bank-archive-confirm-${r.id}`" @click="archive(r)">確定封存</button>
              <button type="button" class="btn btn--sm btn--ghost" :data-testid="`bank-archive-cancel-${r.id}`" @click="confirmArchive = null">取消</button>
            </template>
            <button v-else type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`bank-archive-${r.id}`" @click="confirmArchive = r.id">封存</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-confirm {
  font-size: 0.85rem;
}
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
