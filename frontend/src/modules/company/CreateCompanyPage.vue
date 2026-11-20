<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { accountPost, ApiError, get } from "../../api/client";
import type { CompanySummary, TemplatesResponse } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import { requiredDocuments, useLegalConsent } from "../legal/legal";
import { COMPANY_FIELDS, fieldOf } from "./fields";
import { COMPANY_API } from "./production";
import TaxIdClaimDialog from "./TaxIdClaimDialog.vue";
import "../auth/auth.css";

/**
 * 建立公司：公司名稱、統一編號與產業。建立者成為老闆，進入新公司的首頁。
 * 統一編號先在前端檢查是不是 8 位數字，檢查碼由後端判斷（錯誤時以白話說明）。
 * 雲端版有生效的個資委託處理條款時（`scope: company`），老闆代表公司勾選同意，送出 `accept_dpa: 版本`。
 * 統一編號已被別人建立過公司（409 `tax_id_taken`，只在雲端版）時，可以「提出申請」由平台核對後釋出。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const nameField = fieldOf(COMPANY_FIELDS, "name");
const taxField = fieldOf(COMPANY_FIELDS, "tax_id");
const industryField = fieldOf(COMPANY_FIELDS, "industry");

const name = ref("");
const taxId = ref("");
const industry = ref("");
const templates = ref<TemplatesResponse["items"]>([]);
const busy = ref(false);
const error = ref("");
/** 統一編號已被使用：提供「提出申請」（雲端版才有統一編號申請）。 */
const taken = ref("");
const claimOpen = ref(false);
const legal = useLegalConsent("company");

const firstTime = computed(() => auth.companies.length === 0 && auth.firms.length === 0);

onMounted(async () => {
  if (auth.isCloud) void legal.load();
  try {
    const res = await get<TemplatesResponse>(COMPANY_API.templates);
    templates.value = res.items ?? [];
    industry.value = res.defaults?.industry || templates.value[0]?.id || "";
  } catch {
    error.value = "讀不到產業選項，請重新整理頁面。";
  }
});

async function submit(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  taken.value = "";
  const tax = taxId.value.trim();
  if (!name.value.trim()) {
    error.value = `請填寫「${nameField.label}」。`;
    return;
  }
  if (!/^\d{8}$/.test(tax)) {
    error.value = authErrorMessage(new ApiError(422, "tax_id_invalid", ""));
    return;
  }
  const unchecked = legal.missing();
  if (unchecked.length) {
    error.value = `請先閱讀並勾選同意${unchecked.map((d) => `「${d.label}」`).join("、")}。`;
    return;
  }
  busy.value = true;
  try {
    const body: Record<string, unknown> = { name: name.value.trim(), tax_id: tax, industry: industry.value };
    // 每份文件要帶的欄位由後端給（`request_field`，例如 `accept_dpa`）
    for (const d of legal.documents.value) body[d.request_field] = d.version;
    const res = await accountPost<{ company: CompanySummary; roles: string[]; csrf: string }>(COMPANY_API.company, body);
    // 換上新的 csrf 並切到新公司，再重新讀取公司清單
    auth.applyRotation(res);
    await auth.me().catch(() => null);
    store.reset();
    await router.replace({ path: "/overview", force: true });
  } catch (err) {
    const required = requiredDocuments(err);
    if (required) legal.replace(required);
    error.value = required ? (err as ApiError).message : authErrorMessage(err);
    if (auth.isCloud && err instanceof ApiError && err.code === "tax_id_taken") taken.value = tax;
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-company-create">
    <PageHead
      code="COMPANY · NEW"
      :title="firstTime ? '建立你的公司' : '建立新公司'"
      lead="填好三個欄位就能開始。你會成為這家公司的老闆，之後可以邀請同事加入。"
    />
    <section class="ppage__section">
      <form class="ppage__form" novalidate data-testid="company-create-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">{{ nameField.label }}</span>
          <input v-model="name" type="text" :maxlength="nameField.maxlength" autocomplete="organization" required data-testid="company-name" />
        </label>
        <label class="field">
          <span class="field__label">{{ taxField.label }}</span>
          <input v-model="taxId" type="text" inputmode="numeric" maxlength="8" required class="num" data-testid="company-tax-id" />
          <span class="field__hint">{{ taxField.hint }}</span>
        </label>
        <label class="field">
          <span class="field__label">{{ industryField.label }}</span>
          <select v-model="industry" required data-testid="company-industry">
            <option v-for="t in templates" :key="t.id" :value="t.id">{{ t.name }}{{ t.purpose ? `（${t.purpose}）` : "" }}</option>
          </select>
        </label>
        <fieldset v-if="legal.documents.value.length" class="auth-consent" data-testid="company-legal">
          <legend class="sr-only">同意條款</legend>
          <label v-for="d in legal.documents.value" :key="legal.key(d)" class="auth-consent__item">
            <input v-model="legal.checked.value" type="checkbox" :value="legal.key(d)" :data-testid="`company-accept-${d.kind}`" />
            <span>
              我代表公司閱讀並同意
              <a :href="legal.href(d.kind)" target="_blank" rel="noopener" :data-testid="`company-legal-link-${d.kind}`">{{ d.label }}</a>
              （第 {{ d.version }} 版）
            </span>
          </label>
        </fieldset>
        <p v-if="error" class="ppage__error" role="alert" data-testid="company-create-error">{{ error }}</p>
        <div v-if="taken" class="ppage__row" data-testid="tax-id-taken">
          <span class="ppage__meta">這是你們公司登記的統一編號，卻被別人先建立了公司？可以提出申請，我們核對公司登記資料後會以 email 聯絡你。</span>
          <button type="button" class="btn btn--sm" data-testid="tax-id-claim-open" @click="claimOpen = true">提出申請</button>
        </div>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="company-create-submit">
            {{ busy ? "建立中…" : "建立公司" }}
          </button>
        </div>
      </form>
    </section>
    <section v-if="firstTime" class="ppage__section">
      <h2 class="ppage__section-title">不是要建立公司？</h2>
      <ul class="ppage__list">
        <li class="ppage__row">
          <span class="ppage__meta">要加入同事的公司：請公司老闆從「成員與權限」寄邀請給你，點信中的連結就能加入；已經收到邀請的話，也可以在「我的邀請」直接接受。</span>
          <RouterLink to="/account/invitations" class="btn btn--sm" data-testid="go-invitations">我的邀請</RouterLink>
        </li>
        <li v-if="auth.isCloud" class="ppage__row">
          <span class="ppage__meta">你是記帳士：可以先建立事務所，再邀請客戶公司委任你。</span>
          <RouterLink to="/firm/new" class="btn btn--sm" data-testid="go-create-firm">建立記帳事務所</RouterLink>
        </li>
      </ul>
    </section>
    <TaxIdClaimDialog :open="claimOpen" :tax-id="taken" @close="claimOpen = false" />
  </div>
</template>

<style scoped src="./prod.css"></style>
