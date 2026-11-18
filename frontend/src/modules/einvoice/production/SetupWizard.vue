<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { EinvSettings } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import StepProgress from "../../../ui/StepProgress.vue";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, fetchSettings, mutationWarnings, taipeiTime, TRACKS_PATH } from "./api";
import BacklogPanel from "./BacklogPanel.vue";
import CredentialForm from "./CredentialForm.vue";
import "./einvoice.css";

/**
 * 電子發票設定精靈（§5.4）：七步，每步一句「為什麼要做」與「要去哪裡做」（附財政部、綠界的官方連結）。
 * 每步完成與否照後端的 `steps[].done`；啟用被擋下時（409 `einvoice_not_ready`）把 `detail.missing` 列出的步驟
 * 標成未完成並列出步驟名稱。金鑰只顯示「已設定（末四碼）」。連的是綠界測試替身時頂端提醒。
 * 試開成功後提醒「這張是測試發票，不會列入營業稅」。啟用後顯示累積待送（`BacklogPanel`，空的時不顯示）。
 * 步驟的標題與說明是這個精靈自己的內容（照 §5.4），不是後端代碼的名稱表；步驟鍵與完成狀態都來自後端。
 */
const store = useWorkspaceStore();

interface StepDef {
  key: string;
  title: string;
  why: string;
  where: string;
  links: { label: string; href: string }[];
}
const MOF = { label: "財政部電子發票整合服務平台", href: "https://www.einvoice.nat.gov.tw/" };
const ECPAY_FEE = { label: "綠界電子發票方案與費用", href: "https://www.ecpay.com.tw/Business/invoice_fee/" };
const ECPAY_VENDOR = { label: "綠界電子發票廠商後台", href: "https://einvoice.ecpay.com.tw/" };
const STEPS: StepDef[] = [
  { key: "seller", title: "確認賣方資料", why: "發票上的賣方名稱要和稅籍登記的名稱一致，否則財政部會退件。", where: "在下面填寫；統一編號直接取公司資料，不能改。", links: [] },
  { key: "apply_tracks", title: "申請電子發票字軌", why: "要先向所在地國稅局申請使用電子發票，核准後才能在財政部的平台取號。系統沒辦法代辦。", where: "向國稅局申請，核准後到財政部電子發票整合服務平台取號，完成後在下面打勾。", links: [MOF] },
  { key: "contract", title: "與綠界簽約", why: "發票透過綠界（加值中心）送到財政部，每家公司要自己和綠界簽約，費用由公司自付。", where: "到綠界網站申請電子發票服務，簽約完成後在下面打勾。", links: [ECPAY_FEE] },
  { key: "credentials", title: "填入金鑰", why: "系統要用綠界給你的特店編號與金鑰，才能替你開發票。先用測試環境的金鑰確認連得上。", where: "到綠界廠商後台的「廠商管理」找特店編號、HashKey、HashIV，填在下面再按「測試連線」。", links: [ECPAY_VENDOR] },
  { key: "tracks", title: "設定字軌", why: "發票號碼來自財政部配給你的字軌，要授權給綠界才能用。", where: "在財政部平台把字軌授權給綠界，再回來按「同步字軌」；也可以到字軌頁自己新增字軌區間。", links: [MOF] },
  { key: "trial", title: "試開一張", why: "在測試環境開一張沒有統編、一張有統編的發票，再把它們作廢，確認整個流程走得通。", where: "在下面按「試開」，開好後按「作廢」。", links: [] },
  { key: "live", title: "切換為正式", why: "填入正式環境的金鑰並測試連線，老闆確認後啟用。啟用之後，需要開票的單據才會真的開立。", where: "在下面填正式金鑰、測試連線，再勾選確認並按「啟用電子發票」。", links: [ECPAY_VENDOR] },
];
const TITLE_OF = new Map(STEPS.map((s) => [s.key, s.title]));

const settings = ref<EinvSettings | null>(null);
const loadError = ref("");
/** 啟用被擋下時後端列出的未完成步驟。 */
const missing = ref<string[]>([]);
const errors = ref<Record<string, string>>({});
const notices = ref<Record<string, string[]>>({});
const seller = ref({ seller_name: "", seller_address: "", person_in_charge: "", phone: "" });
const confirm = ref(false);
const suspendReason = ref("");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    settings.value = await fetchSettings();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}
watch(settings, (s) => {
  if (!s) return;
  seller.value = { seller_name: s.seller_name ?? "", seller_address: s.seller_address ?? "", person_in_charge: s.person_in_charge ?? "", phone: s.phone ?? "" };
});

const companyTaxId = computed(() => store.companyView?.company?.tax_id ?? null);
const isDone = (key: string): boolean => Boolean(settings.value?.steps.find((s) => s.key === key)?.done) && !missing.value.includes(key);
const current = computed(() => {
  const i = STEPS.findIndex((s) => !isDone(s.key));
  return i < 0 ? STEPS.length : i;
});
const missingText = computed(() => missing.value.map((k) => TITLE_OF.get(k) ?? k).join("、"));
const status = computed(() => settings.value?.status ?? "");
const trialItems = computed(() => settings.value?.trial.items ?? []);

/** 送出一個命令；失敗時把後端訊息放在那一步，成功時重新讀設定。 */
async function run(step: string, method: "POST" | "PATCH", path: string, body: Record<string, unknown>, done: string[] = [], recordVersion?: number): Promise<boolean> {
  if (store.busy) return false;
  errors.value = { ...errors.value, [step]: "" };
  notices.value = { ...notices.value, [step]: [] };
  const res = await store.run(method, path, body, { localError: true, ...(recordVersion !== undefined ? { recordVersion } : {}) });
  if (res === null) {
    errors.value = { ...errors.value, [step]: store.lastError ? erpErrorMessage(store.lastError) : store.error };
    return false;
  }
  notices.value = { ...notices.value, [step]: [...done, ...mutationWarnings(res)] };
  await load();
  return true;
}

function patch(step: string, body: Record<string, unknown>, done: string[] = []): Promise<boolean> {
  return run(step, "PATCH", EINV_API.settings, body, done, settings.value?.row_version);
}

function saveSeller(): void {
  const body: Record<string, string | null> = {};
  for (const [k, v] of Object.entries(seller.value)) body[k] = v.trim() || null;
  void patch("seller", body, ["賣方資料已儲存。"]);
}

function ack(key: "apply_tracks" | "contract", value: boolean): void {
  void patch(key, { wizard_acks: { [key]: value } });
}

function syncTracks(): void {
  void run("tracks", "POST", EINV_API.tracksSync, {}, ["已向加值中心同步字軌。"]);
}

const TRIAL_NOTE = "這張是測試發票，不會列入營業稅。";
function trial(kind: "b2c" | "b2b"): void {
  void run("trial", "POST", EINV_API.trials, { kind }, [`已試開一張${kind === "b2b" ? "有統編" : "沒有統編"}的發票。${TRIAL_NOTE}`]);
}
function voidTrial(id: string): void {
  void run("trial", "POST", EINV_API.trialVoid(id), {}, ["測試發票已作廢。"]);
}

function setAutoIssue(value: boolean): void {
  void patch("live", { auto_issue: value });
}

async function activate(): Promise<void> {
  if (store.busy || !confirm.value) return;
  errors.value = { ...errors.value, live: "" };
  const res = await store.run("POST", EINV_API.settingsVerb("activate"), { confirm: true }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    const list = err instanceof ApiError && err.code === "einvoice_not_ready" ? err.detail?.missing : null;
    missing.value = Array.isArray(list) ? list.filter((k): k is string => typeof k === "string") : [];
    errors.value = { ...errors.value, live: err ? erpErrorMessage(err) : store.error };
    return;
  }
  missing.value = [];
  confirm.value = false;
  notices.value = { ...notices.value, live: ["電子發票已啟用。"] };
  await load();
}

function suspend(): void {
  const reason = suspendReason.value.trim();
  if (!reason) return;
  void run("live", "POST", EINV_API.settingsVerb("suspend"), { reason }, ["電子發票已暫停，還沒送出的發票會先留著。"]).then((ok) => {
    if (ok) suspendReason.value = "";
  });
}
function resume(): void {
  void run("live", "POST", EINV_API.settingsVerb("resume"), {}, ["電子發票已恢復。"]);
}

const kindText = (kind: string): string => kind.toUpperCase();

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-einv-setup">
    <PageHead code="EIV" title="電子發票設定" lead="跟著七個步驟走，完成後就能自動開立電子發票。每一步都寫了為什麼要做、要去哪裡做。" />
    <p v-if="settings?.stub" class="erp-void" role="status" data-testid="setup-stub">目前連的是綠界測試替身，不是綠界本身；開出的發票都不是真的。</p>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="setup-load-error">{{ loadError }}</p>
    <p v-else-if="!settings" class="ppage__meta" role="status">讀取中…</p>

    <template v-if="settings">
      <section class="ppage__section">
        <StepProgress :steps="STEPS.map((s) => s.title)" :current="current" label="電子發票設定" />
        <p v-if="status === 'live'" class="ppage__ok" data-testid="setup-live">電子發票已啟用<template v-if="settings.activated_at">（{{ taipeiTime(settings.activated_at) }}）</template>。</p>
        <p v-else-if="status === 'suspended'" class="erp-void" role="status" data-testid="setup-suspended">電子發票暫停中<template v-if="settings.suspended_reason">：{{ settings.suspended_reason }}</template></p>
        <p v-if="missing.length" class="ppage__error" role="alert" data-testid="setup-missing">還沒完成：{{ missingText }}</p>
      </section>

      <BacklogPanel v-if="status === 'live'" />

      <section v-for="(step, i) in STEPS" :key="step.key" class="ppage__section einv-step" :class="{ 'einv-step--done': isDone(step.key) }" :data-testid="`setup-step-${step.key}`">
        <div class="ppage__section-head">
          <h2 class="ppage__section-title">{{ i + 1 }}. {{ step.title }}</h2>
          <span class="einv-badge" :data-testid="`setup-step-state-${step.key}`">{{ isDone(step.key) ? "已完成" : "未完成" }}</span>
        </div>
        <p class="einv-step__why"><strong>為什麼：</strong>{{ step.why }}</p>
        <p class="einv-step__where"><strong>去哪裡做：</strong>{{ step.where }}</p>
        <p v-if="step.links.length" class="einv-step__links">
          <a v-for="l in step.links" :key="l.href" :href="l.href" target="_blank" rel="noopener noreferrer">{{ l.label }}</a>
        </p>

        <form v-if="step.key === 'seller'" class="einv-step__form" novalidate @submit.prevent="saveSeller">
          <p v-if="companyTaxId" class="ppage__meta">統一編號：<span class="num">{{ companyTaxId }}</span>（取自公司資料）</p>
          <label class="field"><span class="field__label">賣方名稱（與稅籍登記相同）</span><input v-model="seller.seller_name" type="text" maxlength="60" data-testid="setup-seller-name" /></label>
          <label class="field"><span class="field__label">地址</span><input v-model="seller.seller_address" type="text" maxlength="100" data-testid="setup-seller-address" /></label>
          <label class="field"><span class="field__label">負責人</span><input v-model="seller.person_in_charge" type="text" maxlength="30" data-testid="setup-seller-person" /></label>
          <label class="field"><span class="field__label">電話</span><input v-model="seller.phone" type="tel" maxlength="26" data-testid="setup-seller-phone" /></label>
          <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="setup-seller-save">儲存賣方資料</button></div>
        </form>

        <label v-else-if="step.key === 'apply_tracks' || step.key === 'contract'" class="ppage__check">
          <input
            type="checkbox"
            :checked="settings.wizard_acks[step.key as 'apply_tracks' | 'contract']"
            :disabled="store.busy"
            :data-testid="`setup-ack-${step.key}`"
            @change="ack(step.key as 'apply_tracks' | 'contract', ($event.target as HTMLInputElement).checked)"
          />
          {{ step.key === "apply_tracks" ? "我已向國稅局申請，並在財政部平台取號" : "我已和綠界簽約" }}
        </label>

        <CredentialForm
          v-else-if="step.key === 'credentials'"
          env="test"
          :status="settings.credentials?.test ?? null"
          :merchant-id="settings.merchant_id_test ?? null"
          :ok-at="settings.test_ok_at"
          @changed="load"
        />

        <div v-else-if="step.key === 'tracks'" class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="setup-tracks-sync" @click="syncTracks">同步字軌</button>
          <RouterLink :to="TRACKS_PATH" class="btn" data-testid="setup-tracks-link">看字軌、新增字軌區間</RouterLink>
        </div>

        <template v-else-if="step.key === 'trial'">
          <div class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="setup-trial-b2c" @click="trial('b2c')">試開一張沒有統編的發票（B2C）</button>
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="setup-trial-b2b" @click="trial('b2b')">試開一張有統編的發票（B2B）</button>
          </div>
          <ul v-if="trialItems.length" class="ppage__list" data-testid="setup-trials">
            <li v-for="t in trialItems" :key="t.id" class="ppage__row" :data-testid="`setup-trial-${t.id}`">
              <div class="ppage__main">
                <span class="ppage__name">{{ kindText(t.kind) }} {{ t.number ?? "（沒有號碼）" }}</span>
                <span class="ppage__meta">{{ taipeiTime(t.issued_at) }}・測試發票，不列入營業稅<template v-if="t.status === 'voided'">・已作廢</template></span>
              </div>
              <button v-if="t.status === 'issued'" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`setup-trial-void-${t.id}`" @click="voidTrial(t.id)">作廢</button>
            </li>
          </ul>
        </template>

        <template v-else-if="step.key === 'live'">
          <CredentialForm env="live" :status="settings.credentials?.live ?? null" :merchant-id="settings.merchant_id_live ?? null" :ok-at="settings.live_ok_at" @changed="load" />
          <label class="ppage__check">
            <input type="checkbox" :checked="settings.auto_issue" :disabled="store.busy" data-testid="setup-auto-issue" @change="setAutoIssue(($event.target as HTMLInputElement).checked)" />
            出貨時自動開立發票（關掉的話，發票會先留著，由你在發票頁確認後送出）
          </label>
          <form v-if="status === 'not_configured' || status === 'testing'" class="einv-step__form" novalidate @submit.prevent="activate">
            <label class="ppage__check einv-step__confirm">
              <input v-model="confirm" type="checkbox" data-testid="setup-confirm" />
              我確認啟用：之後需要開票的單據都會真的開立發票
            </label>
            <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy || !confirm" data-testid="setup-activate">啟用電子發票</button></div>
          </form>
          <form v-else-if="status === 'live'" class="einv-step__form" novalidate @submit.prevent="suspend">
            <label class="field"><span class="field__label">要暫停電子發票（例如金鑰外洩），請寫原因</span><input v-model="suspendReason" type="text" maxlength="200" data-testid="setup-suspend-reason" /></label>
            <div class="ppage__actions"><button type="submit" class="btn" :disabled="store.busy || !suspendReason.trim()" data-testid="setup-suspend">暫停電子發票</button></div>
          </form>
          <div v-else-if="status === 'suspended'" class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="setup-resume" @click="resume">恢復電子發票</button>
          </div>
        </template>

        <p v-for="n in notices[step.key] ?? []" :key="n" class="ppage__ok" role="status" :data-testid="`setup-notice-${step.key}`">{{ n }}</p>
        <p v-if="errors[step.key]" class="ppage__error" role="alert" :data-testid="`setup-error-${step.key}`">{{ errors[step.key] }}</p>
      </section>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-step--done {
  border-left: 3px solid var(--accent);
}
.einv-step__why,
.einv-step__where {
  margin: 4px 0;
}
.einv-step__links {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  margin: 4px 0;
}
.einv-step__form {
  display: grid;
  gap: 8px;
  max-width: 560px;
}
.einv-step__confirm {
  font-weight: 600;
}
.ppage__section-head {
  flex-wrap: wrap;
}
</style>
