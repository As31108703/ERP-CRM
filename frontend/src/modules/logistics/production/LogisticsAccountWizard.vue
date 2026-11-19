<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { LogAccount, LogCarrier, LogProvider } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import "../../shared/production/erp.css";
import { fetchCarriers, fetchLogAccounts, fetchProviders, LOG_API, SHIPPING_PATH } from "./logisticsApi";

/**
 * 新增物流帳號（`/erp/logistics/accounts/new`，`logistics:manage`）。可以選的物流服務、寄送方式、連線方式與
 * 憑證欄位（含「去哪裡找」的 `hint`）全部來自後端 `GET /api/v1/logistics/providers`，前端不另存清單：
 * - 有 API 連線（`connections` 有 `api`）的物流服務（例如綠界）：名稱與環境（選項是後端的 `environments`）→
 *   寄送方式（勾了後端標為 `needs_b2c_verification` 的寄送方式時說明測標並有「已完成 B2C 測標」；標為
 *   `needs_sender_cell` 的要填寄件人手機）→ 憑證（送出前清空輸入，之後只顯示「已設定（末四碼）」）
 *   → 完成；排程查詢貨態時照後端的 `poll_note` 說明。
 * - 沒有 API 的（例如黑貓、新竹）：名稱與客代；說明第一版以「上傳單號檔」或「刷單號」帶回單號，並連到
 *   後端 `/carriers` 給的官方貨態查詢頁。
 */
const store = useWorkspaceStore();

type Step = "provider" | "basic" | "credentials" | "done";
const step = ref<Step>("provider");
const providers = ref<LogProvider[]>([]);
const providersLoaded = ref(false);
const providersError = ref("");
const provider = ref("");
const chosen = computed(() => providers.value.find((p) => p.provider === provider.value) ?? null);
/** 可以用 API 自動建單（後端的連線方式有 `api`）。 */
const api = computed(() => Boolean(chosen.value?.connections.some((c) => c.value === "api")));
const credentialFields = computed(() => chosen.value?.credential_fields ?? []);

const form = reactive({ display_name: "", merchant_ref: "", environment: "", services: [] as string[], b2c_verified: false, sender_name: "", sender_phone: "" });
/** 勾選的寄送方式裡，後端標為要填某個欄位的（規則在後端 `/providers`，前端不另存）。 */
const pickedServices = computed(() => (chosen.value?.services ?? []).filter((s) => form.services.includes(s.value)));
const needsB2c = computed(() => api.value && pickedServices.value.some((s) => s.needs_b2c_verification));
const basicError = ref("");
const accountId = ref("");
const account = ref<LogAccount | null>(null);
const carriers = ref<LogCarrier[]>([]);
const trackingUrl = computed(() => carriers.value.find((c) => c.carrier === provider.value)?.tracking_url ?? null);
const carrierLabel = computed(() => carriers.value.find((c) => c.carrier === provider.value)?.label ?? chosen.value?.label ?? "");

function choose(next: LogProvider): void {
  provider.value = next.provider;
  form.services = next.services.length === 1 ? [next.services[0].value] : [];
  form.b2c_verified = false;
  // 預設第一個環境選項（後端依序給，第一個是測試環境）
  form.environment = next.environments[0]?.value ?? "";
  basicError.value = "";
  step.value = "basic";
}

async function reloadAccount(): Promise<void> {
  try {
    account.value = (await fetchLogAccounts()).find((a) => a.id === accountId.value) ?? null;
  } catch {
    account.value = null;
  }
}

/** 以 API 建超商店到店寄件單時一定要有寄件人手機；格式（09 開頭 10 碼）由後端檢查並回原因。 */
const needsCell = computed(() => api.value && pickedServices.value.some((s) => s.needs_sender_cell));

async function createAccount(): Promise<void> {
  if (store.busy || !chosen.value) return;
  basicError.value = "";
  if (!form.display_name.trim()) {
    basicError.value = "請填名稱。";
    return;
  }
  if (!form.services.length) {
    basicError.value = "請至少選一種寄送方式。";
    return;
  }
  if (needsCell.value && !form.sender_phone.trim()) {
    basicError.value = "請填寄件人手機。";
    return;
  }
  const body: Record<string, unknown> = {
    provider: provider.value,
    display_name: form.display_name.trim(),
    connection: api.value ? "api" : (chosen.value.connections[0]?.value ?? "file"),
    services: form.services,
  };
  if (api.value) {
    if (form.environment) body.environment = form.environment;
    body.b2c_verified = needsB2c.value && form.b2c_verified;
    // 寄件人（印在託運單上）；後端把電話正規化（全形、空白、-），不是數字或店到店不是手機時回 422
    const sender: Record<string, string> = {};
    if (form.sender_name.trim()) sender.name = form.sender_name.trim();
    if (form.sender_phone.trim()) sender.phone = form.sender_phone.trim();
    if (Object.keys(sender).length) body.sender = sender;
  } else {
    body.merchant_ref = form.merchant_ref.trim() || null;
  }
  const res = await store.run("POST", LOG_API.accounts, body, { localError: true });
  if (res === null || !res.result) {
    basicError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  accountId.value = res.result;
  await reloadAccount();
  step.value = credentialFields.value.length ? "credentials" : "done";
}

// ---- 憑證 ----
const credValues = reactive<Record<string, string>>({});
const credError = ref("");
const credRetype = ref(false);
const credNotice = ref("");
const canSaveCred = computed(() => !store.busy && credentialFields.value.length > 0 && credentialFields.value.every((f) => (credValues[f.name] ?? "").trim() !== ""));

function clearCredentials(): void {
  for (const k of Object.keys(credValues)) credValues[k] = "";
}

async function saveCredentials(): Promise<void> {
  const fields = credentialFields.value;
  if (!canSaveCred.value) return;
  credError.value = "";
  credNotice.value = "";
  credRetype.value = false;
  const values = Object.fromEntries(fields.map((f) => [f.name, credValues[f.name] ?? ""]));
  // 送出前就清空：值不留在畫面上
  clearCredentials();
  const res = await store.run("PUT", LOG_API.credentials(accountId.value), { values }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    credError.value = err ? erpErrorMessage(err) : store.error;
    credRetype.value = err !== null && (!(err instanceof ApiError) || err.status === 0 || err.status >= 500);
    return;
  }
  await reloadAccount();
  credNotice.value = "憑證已儲存。";
}

function finish(): void {
  clearCredentials();
  step.value = "done";
}

// 離開精靈時清掉還沒送出的憑證輸入
onBeforeUnmount(clearCredentials);

onMounted(() => {
  fetchProviders()
    // 只列後端標為可以建立物流帳號的物流服務
    .then((p) => (providers.value = p.filter((x) => x.account_creatable)))
    .catch((err) => (providersError.value = erpErrorMessage(err)))
    .finally(() => (providersLoaded.value = true));
  fetchCarriers()
    .then((c) => (carriers.value = c))
    .catch(() => (carriers.value = []));
});
</script>

<template>
  <div class="ppage" data-testid="page-logistics-wizard">
    <PageHead code="SHP" title="新增物流帳號" lead="接上物流商，超商寄件單可以直接建立，宅配單號可以批次帶回。" />

    <!-- 1. 物流服務 -->
    <section v-if="step === 'provider'" class="ppage__section" data-testid="lwiz-provider">
      <h2 class="ppage__section-title">用哪一家物流？</h2>
      <p v-if="providersError" class="ppage__error" role="alert">{{ providersError }}</p>
      <p v-else-if="!providersLoaded" class="ppage__meta" role="status">讀取中…</p>
      <div class="lwiz-choices">
        <button v-for="p in providers" :key="p.provider" type="button" class="lwiz-choice" :data-testid="`lwiz-provider-${p.provider}`" @click="choose(p)">
          <strong>{{ p.label }}</strong>
          <span>{{ p.connections.some((c) => c.value === "api") ? "系統直接建立寄件單，貨態自動更新。" : "在物流商的系統建單後，把單號帶回本系統。" }}</span>
          <span v-if="p.services.length" class="lwiz-explain">{{ p.services.map((s) => s.label).join("、") }}</span>
        </button>
      </div>
    </section>

    <!-- 2. 名稱與寄送方式 -->
    <section v-else-if="step === 'basic' && chosen" class="ppage__section" data-testid="lwiz-basic">
      <h2 class="ppage__section-title">{{ chosen.label }}</h2>
      <form class="ppage__form lwiz-form" novalidate @submit.prevent="createAccount">
        <label class="field">
          <span class="field__label">名稱 *</span>
          <input v-model="form.display_name" type="text" maxlength="100" data-testid="lwiz-name" />
          <span class="field__hint">自己看得懂就好，例如「超商寄件」「宅配」。</span>
        </label>

        <template v-if="api">
          <fieldset v-if="chosen.environments.length" class="ppage__checks">
            <legend>環境</legend>
            <label v-for="e in chosen.environments" :key="e.value" class="ppage__check"><input v-model="form.environment" type="radio" :value="e.value" :data-testid="`lwiz-env-${e.value}`" /> {{ e.label }}<template v-if="e.hint">（{{ e.hint }}）</template></label>
          </fieldset>
          <p class="field__hint">測試帳號與正式帳號是分開的，下一步填的憑證要和這裡選的環境相同。</p>
        </template>
        <fieldset class="ppage__checks">
          <legend>寄送方式</legend>
          <label v-for="s in chosen.services" :key="s.value" class="ppage__check lwiz-service">
            <input v-model="form.services" type="checkbox" :value="s.value" :data-testid="`lwiz-service-${s.value}`" />
            <span>{{ s.label }}</span>
          </label>
        </fieldset>
        <template v-if="api">
          <div v-if="needsB2c" class="lwiz-b2c" data-testid="lwiz-b2c">
            <p class="ppage__meta">大宗寄倉（B2C）要先完成物流商的測標驗證：在物流商後台申請，印出測試標籤送到物流中心，通過後才可以正式寄件。還沒通過時先不要勾，系統不會用大宗寄倉建正式寄件單。</p>
            <label class="ppage__check"><input v-model="form.b2c_verified" type="checkbox" data-testid="lwiz-b2c-verified" /> 已完成 B2C 測標</label>
          </div>
          <label class="field">
            <span class="field__label">寄件人姓名</span>
            <input v-model="form.sender_name" type="text" maxlength="100" autocomplete="off" data-testid="lwiz-sender-name" />
          </label>
          <label class="field">
            <span class="field__label">寄件人手機<template v-if="needsCell">（必填）</template></span>
            <input v-model="form.sender_phone" type="tel" inputmode="tel" maxlength="20" autocomplete="off" :required="needsCell" :aria-required="needsCell" data-testid="lwiz-sender-phone" />
            <span class="field__hint">印在託運單上。</span>
          </label>
        </template>
        <label v-else class="field">
          <span class="field__label">客代（可以不填）</span>
          <input v-model="form.merchant_ref" type="text" maxlength="100" data-testid="lwiz-merchant-ref" />
          <span class="field__hint">去哪裡找：{{ chosen.label }}給你的契約客戶代號，寫在合約或物流商系統的帳號資料裡。</span>
        </label>

        <p v-if="!api" class="erp-void" role="note" data-testid="lwiz-file-note">
          第一版不直接串接{{ chosen.label }}的系統：在{{ chosen.label }}建好託運單後，到出貨頁的「宅配」用「上傳單號檔」或「刷單號」把單號帶回來。
        </p>
        <p v-if="basicError" class="ppage__error" role="alert" data-testid="lwiz-basic-error">{{ basicError }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="lwiz-create">建立物流帳號</button>
          <button type="button" class="btn" @click="step = 'provider'">上一步</button>
        </div>
      </form>
    </section>

    <!-- 3. 憑證（後端的 credential_fields） -->
    <section v-else-if="step === 'credentials' && chosen && credentialFields.length" class="ppage__section" data-testid="lwiz-credentials">
      <h2 class="ppage__section-title">填入{{ chosen.label }}的介接資料</h2>
      <p class="ppage__meta" data-testid="lwiz-cred-status">
        目前的憑證：{{ account?.credential?.configured ? `已設定（末四碼 ${account.credential.last4 ?? "—"}）` : "尚未設定" }}
      </p>
      <form class="ppage__form lwiz-form" novalidate autocomplete="off" data-testid="lwiz-cred-form" @submit.prevent="saveCredentials">
        <label v-for="f in credentialFields" :key="f.name" class="field">
          <span class="field__label">{{ f.label }}（重新輸入才會更新）</span>
          <input v-model="credValues[f.name]" type="password" maxlength="200" autocomplete="new-password" spellcheck="false" :data-testid="`lwiz-cred-${f.name}`" />
          <span v-if="f.hint" class="field__hint">去哪裡找：{{ f.hint }}</span>
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn" :disabled="!canSaveCred" data-testid="lwiz-cred-save">儲存憑證</button>
        </div>
      </form>
      <p v-if="credNotice" class="ppage__ok" role="status">{{ credNotice }}</p>
      <p v-if="credError" class="ppage__error" role="alert" data-testid="lwiz-cred-error">{{ credError }}</p>
      <p v-if="credRetype" class="ppage__error" role="alert" data-testid="lwiz-cred-retype">憑證沒有確定存好，請重新輸入每一欄再儲存一次。</p>
      <div class="ppage__actions">
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="lwiz-cred-next" @click="finish">{{ account?.credential?.configured ? "完成" : "先跳過，之後到出貨頁的物流帳號設定" }}</button>
      </div>
    </section>

    <!-- 4. 完成 -->
    <section v-else-if="step === 'done'" class="ppage__section" data-testid="lwiz-done">
      <h2 class="ppage__section-title">已新增物流帳號</h2>
      <p v-if="account" class="ppage__meta" data-testid="lwiz-summary">
        {{ account.display_name }}：{{ account.provider_label }}・{{ account.environment_label }}・{{ account.status_label }}<template v-if="account.services.length">・{{ account.services.map((s) => s.label).join("、") }}</template>
      </p>
      <template v-if="api">
        <p v-if="account?.poll_note" class="erp-void" role="note" data-testid="lwiz-poll-note">
          這台系統目前收不到{{ chosen?.label ?? "物流商" }}的貨態通知（網址不是對外的 https）。{{ account.poll_note }}
        </p>
        <p v-if="account?.credential && !account.credential.configured" class="ppage__meta" data-testid="lwiz-cred-later">API 憑證還沒設定：之後到出貨頁的物流帳號按「設定憑證」補上，才能建立寄件單。</p>
        <p class="ppage__meta">到出貨頁的「超商」勾選訂單，就可以建立超商寄件單並列印標籤。</p>
      </template>
      <template v-else>
        <p class="ppage__meta" data-testid="lwiz-file-done">在{{ carrierLabel }}的系統建好託運單後，到出貨頁的「宅配」用「上傳單號檔」或「刷單號」把單號帶回來；買家與你都可以到官方網站查貨態。</p>
        <a v-if="trackingUrl" :href="trackingUrl" target="_blank" rel="noopener noreferrer" data-testid="lwiz-tracking-url">打開{{ carrierLabel }}的貨態查詢頁</a>
      </template>
      <div class="ppage__actions">
        <RouterLink :to="SHIPPING_PATH" class="btn btn--primary" data-testid="lwiz-to-shipping">到出貨頁</RouterLink>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.lwiz-choices {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 10px;
}
.lwiz-choice {
  display: grid;
  gap: 4px;
  text-align: left;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}
.lwiz-form {
  max-width: 560px;
}
.lwiz-service span {
  display: grid;
}
.lwiz-explain {
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.lwiz-b2c {
  display: grid;
  gap: 6px;
  padding: 8px 10px;
  border: 1px dashed var(--line);
}
@media (max-width: 760px) {
  .lwiz-choices {
    grid-template-columns: 1fr;
  }
}
</style>
