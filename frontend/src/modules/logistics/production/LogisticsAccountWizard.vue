<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { LogAccount, LogCarrier } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import "../../shared/production/erp.css";
import { fetchCarriers, fetchLogAccounts, LOG_API, SHIPPING_PATH } from "./logisticsApi";

/**
 * 新增物流帳號（`/erp/logistics/accounts/new`，`logistics:manage`）：
 * - 綠界：名稱與環境 → 寄送方式（大宗寄倉要先完成測標，勾「已完成 B2C 測標」）→ 特店編號、HashKey、HashIV
 *   （每一欄說明去綠界廠商後台哪裡找；送出前清空輸入，之後只顯示「已設定（末四碼）」）→ 完成。
 *   後端的 `push_reachable` 是 false 時說明「貨態每 6 小時查詢一次」。
 * - 黑貓、新竹：只有名稱與客代；第一版以「上傳單號檔」或「刷單號」帶回單號，並連到後端給的官方貨態查詢頁。
 * 物流服務的選項、每一步的說明與「去哪裡找」是產品文字（裁定 R-25 的 HELP 先例）；建立後的名稱、寄送方式、
 * 狀態一律顯示後端的 `*_label`。
 */
const store = useWorkspaceStore();

interface ProviderHelp {
  title: string;
  explain: string;
  /** 寄送方式（建立時送出的值與說明）。 */
  services: { value: string; title: string; explain: string }[];
  /** 這個物流服務要設定的 API 憑證（欄位與「去哪裡找」）；沒有時是自行建單、帶回單號。 */
  credentials: { key: string; title: string; where: string }[] | null;
}

const ECPAY_BACKEND = "綠界「廠商管理後台」→「系統開發管理」→「系統介接設定」";
const HELP: Record<string, ProviderHelp> = {
  ecpay: {
    title: "綠界科技（超商取貨）",
    explain: "系統直接向綠界建立寄件單、列印標籤，貨態自動更新。要先有綠界的物流服務帳號。",
    services: [
      { value: "cvs_c2c", title: "超商店到店（C2C）", explain: "到超商櫃檯寄件，買家在指定門市取貨。" },
      { value: "cvs_b2c", title: "超商大宗寄倉（B2C）", explain: "整批送到物流中心再配到門市。要先向綠界申請並完成「測標」（印測試標籤送物流中心驗證），通過後才能正式寄件。" },
    ],
    credentials: [
      { key: "merchant_id", title: "特店編號（MerchantID）", where: `登入綠界廠商管理後台，首頁右上角或${ECPAY_BACKEND}可以看到特店編號。` },
      { key: "hash_key", title: "HashKey", where: `${ECPAY_BACKEND}的「介接 HashKey」。` },
      { key: "hash_iv", title: "HashIV", where: `${ECPAY_BACKEND}的「介接 HashIV」，在 HashKey 的下面。` },
    ],
  },
  tcat: {
    title: "黑貓宅急便",
    explain: "在黑貓的系統建好託運單後，把單號帶回本系統。",
    services: [{ value: "home", title: "宅配", explain: "" }],
    credentials: null,
  },
  hct: {
    title: "新竹物流",
    explain: "在新竹物流的系統建好託運單後，把單號帶回本系統。",
    services: [{ value: "home", title: "宅配", explain: "" }],
    credentials: null,
  },
};
const PROVIDERS = Object.keys(HELP);

type Step = "provider" | "basic" | "credentials" | "done";
const step = ref<Step>("provider");
const provider = ref("");
const help = computed(() => HELP[provider.value] ?? null);
const api = computed(() => Boolean(help.value?.credentials));

const form = reactive({ display_name: "", merchant_ref: "", environment: "test", services: [] as string[], b2c_verified: false });
const basicError = ref("");
const accountId = ref("");
const account = ref<LogAccount | null>(null);
const carriers = ref<LogCarrier[]>([]);
const trackingUrl = computed(() => carriers.value.find((c) => c.carrier === provider.value)?.tracking_url ?? null);
const carrierLabel = computed(() => carriers.value.find((c) => c.carrier === provider.value)?.label ?? help.value?.title ?? "");

function choose(next: string): void {
  provider.value = next;
  form.services = HELP[next].services.length === 1 ? [HELP[next].services[0].value] : [];
  form.b2c_verified = false;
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

async function createAccount(): Promise<void> {
  if (store.busy || !help.value) return;
  basicError.value = "";
  if (!form.display_name.trim()) {
    basicError.value = "請填名稱。";
    return;
  }
  if (!form.services.length) {
    basicError.value = "請至少選一種寄送方式。";
    return;
  }
  const body: Record<string, unknown> = {
    provider: provider.value,
    display_name: form.display_name.trim(),
    connection: api.value ? "api" : "file",
    services: form.services,
  };
  if (api.value) {
    body.environment = form.environment;
    body.b2c_verified = form.services.includes("cvs_b2c") && form.b2c_verified;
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
  step.value = api.value ? "credentials" : "done";
}

// ---- 憑證 ----
const credValues = reactive<Record<string, string>>({});
const credError = ref("");
const credRetype = ref(false);
const credNotice = ref("");
const canSaveCred = computed(() => !store.busy && (help.value?.credentials ?? []).every((f) => (credValues[f.key] ?? "").trim() !== ""));

function clearCredentials(): void {
  for (const k of Object.keys(credValues)) credValues[k] = "";
}

async function saveCredentials(): Promise<void> {
  const fields = help.value?.credentials;
  if (!fields || !canSaveCred.value) return;
  credError.value = "";
  credNotice.value = "";
  credRetype.value = false;
  const values = Object.fromEntries(fields.map((f) => [f.key, credValues[f.key] ?? ""]));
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
      <div class="lwiz-choices">
        <button v-for="p in PROVIDERS" :key="p" type="button" class="lwiz-choice" :data-testid="`lwiz-provider-${p}`" @click="choose(p)">
          <strong>{{ HELP[p].title }}</strong>
          <span>{{ HELP[p].explain }}</span>
        </button>
      </div>
    </section>

    <!-- 2. 名稱與寄送方式 -->
    <section v-else-if="step === 'basic' && help" class="ppage__section" data-testid="lwiz-basic">
      <h2 class="ppage__section-title">{{ help.title }}</h2>
      <form class="ppage__form lwiz-form" novalidate @submit.prevent="createAccount">
        <label class="field">
          <span class="field__label">名稱 *</span>
          <input v-model="form.display_name" type="text" maxlength="100" data-testid="lwiz-name" />
          <span class="field__hint">自己看得懂就好，例如「綠界超商」「黑貓宅配」。</span>
        </label>

        <template v-if="api">
          <fieldset class="ppage__checks">
            <legend>環境</legend>
            <label class="ppage__check"><input v-model="form.environment" type="radio" value="test" data-testid="lwiz-env-test" /> 測試環境（先試著建單，不會真的寄出）</label>
            <label class="ppage__check"><input v-model="form.environment" type="radio" value="live" data-testid="lwiz-env-live" /> 正式環境</label>
          </fieldset>
          <p class="field__hint">去哪裡找：綠界的測試帳號與正式帳號是分開的，下一步填的特店編號要和這裡選的環境相同。</p>
          <fieldset class="ppage__checks">
            <legend>寄送方式</legend>
            <label v-for="s in help.services" :key="s.value" class="ppage__check lwiz-service">
              <input v-model="form.services" type="checkbox" :value="s.value" :data-testid="`lwiz-service-${s.value}`" />
              <span><strong>{{ s.title }}</strong><span v-if="s.explain" class="lwiz-explain">{{ s.explain }}</span></span>
            </label>
          </fieldset>
          <div v-if="form.services.includes('cvs_b2c')" class="lwiz-b2c" data-testid="lwiz-b2c">
            <p class="ppage__meta">大宗寄倉（B2C）要先完成綠界的測標驗證：在綠界廠商後台申請，印出測試標籤送到物流中心，綠界通知通過後才可以正式寄件。還沒通過時先不要勾，系統不會用大宗寄倉建正式寄件單。</p>
            <label class="ppage__check"><input v-model="form.b2c_verified" type="checkbox" data-testid="lwiz-b2c-verified" /> 已完成 B2C 測標</label>
          </div>
        </template>
        <label v-else class="field">
          <span class="field__label">客代（可以不填）</span>
          <input v-model="form.merchant_ref" type="text" maxlength="100" data-testid="lwiz-merchant-ref" />
          <span class="field__hint">去哪裡找：{{ help.title }}給你的契約客戶代號，寫在合約或物流商系統的帳號資料裡。</span>
        </label>

        <p v-if="!api" class="erp-void" role="note" data-testid="lwiz-file-note">
          第一版不直接串接{{ help.title }}的系統：在{{ help.title }}建好託運單後，到出貨頁的「宅配」用「上傳單號檔」或「刷單號」把單號帶回來。
        </p>
        <p v-if="basicError" class="ppage__error" role="alert" data-testid="lwiz-basic-error">{{ basicError }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="lwiz-create">建立物流帳號</button>
          <button type="button" class="btn" @click="step = 'provider'">上一步</button>
        </div>
      </form>
    </section>

    <!-- 3. 憑證（只有綠界） -->
    <section v-else-if="step === 'credentials' && help?.credentials" class="ppage__section" data-testid="lwiz-credentials">
      <h2 class="ppage__section-title">填入綠界的介接資料</h2>
      <p class="ppage__meta" data-testid="lwiz-cred-status">
        目前的憑證：{{ account?.credential?.configured ? `已設定（末四碼 ${account.credential.last4 ?? "—"}）` : "尚未設定" }}
      </p>
      <form class="ppage__form lwiz-form" novalidate autocomplete="off" data-testid="lwiz-cred-form" @submit.prevent="saveCredentials">
        <label v-for="f in help.credentials" :key="f.key" class="field">
          <span class="field__label">{{ f.title }}（重新輸入才會更新）</span>
          <input v-model="credValues[f.key]" type="password" maxlength="200" autocomplete="new-password" spellcheck="false" :data-testid="`lwiz-cred-${f.key}`" />
          <span class="field__hint">去哪裡找：{{ f.where }}</span>
        </label>
        <div class="ppage__actions">
          <button type="submit" class="btn" :disabled="!canSaveCred" data-testid="lwiz-cred-save">儲存憑證</button>
        </div>
      </form>
      <p v-if="credNotice" class="ppage__ok" role="status">{{ credNotice }}</p>
      <p v-if="credError" class="ppage__error" role="alert" data-testid="lwiz-cred-error">{{ credError }}</p>
      <p v-if="credRetype" class="ppage__error" role="alert" data-testid="lwiz-cred-retype">憑證沒有確定存好，請重新輸入每一欄再儲存一次。</p>
      <div class="ppage__actions">
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="lwiz-cred-next" @click="finish">{{ account?.credential?.configured ? "完成" : "先跳過，之後再設定" }}</button>
      </div>
    </section>

    <!-- 4. 完成 -->
    <section v-else-if="step === 'done'" class="ppage__section" data-testid="lwiz-done">
      <h2 class="ppage__section-title">已新增物流帳號</h2>
      <p v-if="account" class="ppage__meta" data-testid="lwiz-summary">
        {{ account.display_name }}：{{ account.provider_label }}・{{ account.environment_label }}・{{ account.status_label }}<template v-if="account.services.length">・{{ account.services.map((s) => s.label).join("、") }}</template>
      </p>
      <template v-if="api">
        <p v-if="account?.push_reachable === false" class="erp-void" role="note" data-testid="lwiz-poll-note">
          這台系統目前收不到綠界的貨態通知（網址不是對外的 https），貨態每 6 小時查詢一次。
        </p>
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
