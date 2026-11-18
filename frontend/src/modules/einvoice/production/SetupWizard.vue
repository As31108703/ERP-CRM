<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { EinvMissing, EinvSettings } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import StepProgress from "../../../ui/StepProgress.vue";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { EINV_API, fetchSettings, mutationWarnings, taipeiTime, TRACKS_PATH } from "./api";
import BacklogPanel from "./BacklogPanel.vue";
import CredentialForm from "./CredentialForm.vue";
import "./einvoice.css";

/**
 * 電子發票設定精靈（§5.4）：有哪幾步、步驟名稱與完成與否都照後端的 `steps[{key, label, done}]`；
 * 每步一句「為什麼要做」與「要去哪裡做」（附財政部、綠界的官方連結）是這個精靈自己的說明（`HELP`，照 §5.4），
 * 沒有說明的新步驟照樣顯示後端的名稱。啟用或恢復被擋下時（409 `einvoice_not_ready`），`detail.missing`
 * 的每一項 `{key, step, label}` 照登 `label`，並把 `step` 那一步標成未完成；每次重新讀取設定就清掉
 * （以後端最新的 `steps` 為準）。狀態照登 `status_label`，啟用、暫停、恢復照後端的 `actions`。
 * 金鑰只顯示「已設定（末四碼）」。連的是綠界測試替身時頂端提醒。試開成功後提醒「這張是測試發票，不會列入
 * 營業稅」，試開發票的狀態與作廢照後端。命令失敗時也重新讀取設定（例如別人剛改過的 409），勾選框改回原值。
 * 累積待送（`BacklogPanel`）照它自己的 `actions`，空的時不顯示。
 * 賣方資料與預設值的表單只在第一次讀到設定、或那張表單自己儲存成功時改成後端的值；其他命令後的重新讀取
 * （同步字軌、勾選、儲存失敗）不會蓋掉還沒儲存的輸入。
 */
const store = useWorkspaceStore();

interface StepHelp {
  why: string;
  where: string;
  links: { label: string; href: string }[];
}
const MOF = { label: "財政部電子發票整合服務平台", href: "https://www.einvoice.nat.gov.tw/" };
const ECPAY_FEE = { label: "綠界電子發票方案與費用", href: "https://www.ecpay.com.tw/Business/invoice_fee/" };
const ECPAY_VENDOR = { label: "綠界電子發票廠商後台", href: "https://einvoice.ecpay.com.tw/" };
const HELP: Record<string, StepHelp> = {
  seller: { why: "發票上的賣方名稱要和稅籍登記的名稱一致，否則財政部會退件。", where: "在下面填寫；統一編號直接取公司資料，不能改。", links: [] },
  apply_tracks: { why: "要先向所在地國稅局申請使用電子發票，核准後才能在財政部的平台取號。系統沒辦法代辦。", where: "向國稅局申請，核准後到財政部電子發票整合服務平台取號，完成後在下面打勾。", links: [MOF] },
  contract: { why: "發票透過綠界（加值中心）送到財政部，每家公司要自己和綠界簽約，費用由公司自付。", where: "到綠界網站申請電子發票服務，簽約完成後在下面打勾。", links: [ECPAY_FEE] },
  credentials: { why: "系統要用綠界給你的特店編號與金鑰，才能替你開發票。先用測試環境的金鑰確認連得上。", where: "到綠界廠商後台的「廠商管理」找特店編號、HashKey、HashIV，填在下面再按「測試連線」。", links: [ECPAY_VENDOR] },
  tracks: { why: "發票號碼來自財政部配給你的字軌，要授權給綠界才能用。", where: "在財政部平台把字軌授權給綠界，再回來按「同步字軌」；也可以到字軌頁自己新增字軌區間。", links: [MOF] },
  trial: { why: "在測試環境開一張沒有統編、一張有統編的發票，再把它們作廢，確認整個流程走得通。", where: "在下面按「試開」，開好後按「作廢」。", links: [] },
  live: { why: "填入正式環境的金鑰並測試連線，老闆確認後啟用。啟用之後，需要開票的單據才會真的開立。", where: "在下面填正式金鑰、測試連線，再勾選確認並按「啟用電子發票」。", links: [ECPAY_VENDOR] },
};

const settings = ref<EinvSettings | null>(null);
const loadError = ref("");
/** 啟用或恢復被擋下時後端列出的缺少項目；每次重新讀取設定就清掉。 */
const missing = ref<EinvMissing[]>([]);
const errors = ref<Record<string, string>>({});
const notices = ref<Record<string, string[]>>({});
const seller = ref({ seller_name: "", seller_address: "", person_in_charge: "", phone: "" });
const defaults = ref({ default_carrier_policy: "", default_zero_tax_reason: "", default_customs_clearance_mark: "" });
const confirm = ref(false);
const suspendReason = ref("");
const { options } = useErpOptions();

/** 把賣方資料表單改成後端的值。 */
function seedSeller(s: EinvSettings): void {
  seller.value = { seller_name: s.seller_name ?? "", seller_address: s.seller_address ?? "", person_in_charge: s.person_in_charge ?? "", phone: s.phone ?? "" };
}
/** 把預設值表單改成後端的值。 */
function seedDefaults(s: EinvSettings): void {
  defaults.value = { default_carrier_policy: s.default_carrier_policy ?? "", default_zero_tax_reason: s.default_zero_tax_reason ?? "", default_customs_clearance_mark: s.default_customs_clearance_mark ?? "" };
}

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const first = settings.value === null;
    const s = await fetchSettings();
    settings.value = s;
    missing.value = [];
    if (first) {
      seedSeller(s);
      seedDefaults(s);
    }
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

const companyTaxId = computed(() => store.companyView?.company?.tax_id ?? null);
const steps = computed(() => settings.value?.steps ?? []);
const isDone = (key: string): boolean => Boolean(steps.value.find((s) => s.key === key)?.done) && !missing.value.some((m) => m.step === key);
const current = computed(() => {
  const i = steps.value.findIndex((s) => !isDone(s.key));
  return i < 0 ? steps.value.length : i;
});
const missingOf = (key: string): EinvMissing[] => missing.value.filter((m) => m.step === key);
const status = computed(() => settings.value?.status ?? "");
const actions = computed(() => settings.value?.actions ?? { activate: false, suspend: false, resume: false });
const trialItems = computed(() => settings.value?.trial.items ?? []);

/** 409 `einvoice_not_ready` 的缺少項目（`detail.missing`）；其他錯誤是空陣列。 */
function missingFrom(err: unknown): EinvMissing[] {
  const list = err instanceof ApiError && err.code === "einvoice_not_ready" ? err.detail?.missing : null;
  if (!Array.isArray(list)) return [];
  return list.filter((m): m is EinvMissing => Boolean(m) && typeof m === "object" && typeof (m as EinvMissing).step === "string" && typeof (m as EinvMissing).label === "string");
}

/**
 * 送出一個命令。成功時重新讀設定並顯示說明與後端的提醒；失敗時也重新讀設定（別人剛改過時拿到新的
 * row_version，畫面回到後端的值），再把後端訊息放在那一步、列出缺少的項目。
 */
async function run(step: string, method: "POST" | "PATCH", path: string, body: Record<string, unknown>, done: string[] = [], recordVersion?: number): Promise<boolean> {
  if (store.busy) return false;
  errors.value = { ...errors.value, [step]: "" };
  notices.value = { ...notices.value, [step]: [] };
  const res = await store.run(method, path, body, { localError: true, ...(recordVersion !== undefined ? { recordVersion } : {}) });
  if (res === null) {
    const err = store.lastError;
    const message = err ? erpErrorMessage(err) : store.error;
    await load();
    missing.value = missingFrom(err);
    errors.value = { ...errors.value, [step]: message };
    return false;
  }
  notices.value = { ...notices.value, [step]: [...done, ...mutationWarnings(res)] };
  await load();
  return true;
}

function patch(step: string, body: Record<string, unknown>, done: string[] = []): Promise<boolean> {
  return run(step, "PATCH", EINV_API.settings, body, done, settings.value?.row_version);
}

async function saveSeller(): Promise<void> {
  const body: Record<string, string | null> = {};
  for (const [k, v] of Object.entries(seller.value)) body[k] = v.trim() || null;
  if ((await patch("seller", body, ["賣方資料已儲存。"])) && settings.value) seedSeller(settings.value);
}

async function saveDefaults(): Promise<void> {
  const d = defaults.value;
  if ((await patch("defaults", { default_carrier_policy: d.default_carrier_policy || undefined, default_zero_tax_reason: d.default_zero_tax_reason || null, default_customs_clearance_mark: d.default_customs_clearance_mark || null }, ["預設值已儲存。"])) && settings.value) seedDefaults(settings.value);
}

/** 勾選框：送出後失敗就把畫面改回後端的值（`:checked` 沒變時 Vue 不會自己改回去）。 */
async function toggle(event: Event, step: string, body: Record<string, unknown>, saved: () => boolean): Promise<void> {
  const box = event.target as HTMLInputElement;
  const ok = await patch(step, body);
  if (!ok) box.checked = saved();
}

function ack(event: Event, key: "apply_tracks" | "contract"): void {
  const value = (event.target as HTMLInputElement).checked;
  void toggle(event, key, { wizard_acks: { [key]: value } }, () => settings.value?.wizard_acks[key] ?? false);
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

function setAutoIssue(event: Event): void {
  const value = (event.target as HTMLInputElement).checked;
  void toggle(event, "live", { auto_issue: value }, () => settings.value?.auto_issue ?? false);
}

async function activate(): Promise<void> {
  if (!confirm.value) return;
  if (await run("live", "POST", EINV_API.settingsVerb("activate"), { confirm: true }, ["電子發票已啟用。"])) confirm.value = false;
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
    <PageHead code="EIV" title="電子發票設定" lead="跟著步驟走，完成後就能自動開立電子發票。每一步都寫了為什麼要做、要去哪裡做。" />
    <p v-if="settings?.stub" class="erp-void" role="status" data-testid="setup-stub">目前連的是綠界測試替身，不是綠界本身；開出的發票都不是真的。</p>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="setup-load-error">{{ loadError }}</p>
    <p v-else-if="!settings" class="ppage__meta" role="status">讀取中…</p>

    <template v-if="settings">
      <section class="ppage__section">
        <StepProgress :steps="steps.map((s) => s.label)" :current="current" label="電子發票設定" />
        <p class="ppage__meta" data-testid="setup-status">目前狀態：{{ settings.status_label }}<template v-if="status === 'live' && settings.activated_at">（{{ taipeiTime(settings.activated_at) }} 啟用）</template><template v-if="settings.suspended_reason">：{{ settings.suspended_reason }}</template></p>
        <div v-if="missing.length" class="ppage__error" role="alert" data-testid="setup-missing">
          <p>還沒完成：</p>
          <ul>
            <li v-for="m in missing" :key="m.key">{{ m.label }}</li>
          </ul>
        </div>
      </section>

      <BacklogPanel />

      <section v-for="(step, i) in steps" :key="step.key" class="ppage__section einv-step" :class="{ 'einv-step--done': isDone(step.key) }" :data-testid="`setup-step-${step.key}`">
        <div class="ppage__section-head">
          <h2 class="ppage__section-title">{{ i + 1 }}. {{ step.label }}</h2>
          <span class="einv-badge" :data-testid="`setup-step-state-${step.key}`">{{ isDone(step.key) ? "已完成" : "未完成" }}</span>
        </div>
        <template v-if="HELP[step.key]">
          <p class="einv-step__why"><strong>為什麼：</strong>{{ HELP[step.key].why }}</p>
          <p class="einv-step__where"><strong>去哪裡做：</strong>{{ HELP[step.key].where }}</p>
          <p v-if="HELP[step.key].links.length" class="einv-step__links">
            <a v-for="l in HELP[step.key].links" :key="l.href" :href="l.href" target="_blank" rel="noopener noreferrer">{{ l.label }}</a>
          </p>
        </template>
        <ul v-if="missingOf(step.key).length" class="einv-step__missing" :data-testid="`setup-missing-${step.key}`">
          <li v-for="m in missingOf(step.key)" :key="m.key">還沒完成：{{ m.label }}</li>
        </ul>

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
            @change="ack($event, step.key as 'apply_tracks' | 'contract')"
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
                <span class="ppage__meta">{{ taipeiTime(t.issued_at) }}・{{ t.status_label }}・測試發票，不列入營業稅</span>
              </div>
              <button v-if="t.actions?.void" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`setup-trial-void-${t.id}`" @click="voidTrial(t.id)">作廢</button>
            </li>
          </ul>
        </template>

        <template v-else-if="step.key === 'live'">
          <CredentialForm env="live" :status="settings.credentials?.live ?? null" :merchant-id="settings.merchant_id_live ?? null" :ok-at="settings.live_ok_at" @changed="load" />
          <label class="ppage__check">
            <input type="checkbox" :checked="settings.auto_issue" :disabled="store.busy" data-testid="setup-auto-issue" @change="setAutoIssue($event)" />
            出貨時自動開立發票（關掉的話，發票會先留著，由你在發票頁確認後送出）
          </label>
          <form v-if="actions.activate" class="einv-step__form" novalidate @submit.prevent="activate">
            <label class="ppage__check einv-step__confirm">
              <input v-model="confirm" type="checkbox" data-testid="setup-confirm" />
              我確認啟用：之後需要開票的單據都會真的開立發票
            </label>
            <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy || !confirm" data-testid="setup-activate">啟用電子發票</button></div>
          </form>
          <form v-if="actions.suspend" class="einv-step__form" novalidate @submit.prevent="suspend">
            <label class="field"><span class="field__label">要暫停電子發票（例如金鑰外洩），請寫原因</span><input v-model="suspendReason" type="text" maxlength="200" data-testid="setup-suspend-reason" /></label>
            <div class="ppage__actions"><button type="submit" class="btn" :disabled="store.busy || !suspendReason.trim()" data-testid="setup-suspend">暫停電子發票</button></div>
          </form>
          <div v-if="actions.resume" class="ppage__actions">
            <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="setup-resume" @click="resume">恢復電子發票</button>
          </div>
        </template>

        <p v-for="n in notices[step.key] ?? []" :key="n" class="ppage__ok" role="status" :data-testid="`setup-notice-${step.key}`">{{ n }}</p>
        <p v-if="errors[step.key]" class="ppage__error" role="alert" :data-testid="`setup-error-${step.key}`">{{ errors[step.key] }}</p>
      </section>

      <section class="ppage__section" data-testid="setup-defaults">
        <h2 class="ppage__section-title">開立的預設值</h2>
        <p class="ppage__meta">沒有載具也沒有捐贈的發票怎麼交給買方，以及零稅率發票的預設原因與通關方式。之後都可以再改。</p>
        <form class="einv-step__form" novalidate @submit.prevent="saveDefaults">
          <label class="field">
            <span class="field__label">沒有載具也不捐贈時</span>
            <select v-model="defaults.default_carrier_policy" data-testid="setup-default-carrier">
              <option v-for="o in options.einvoice_default_carrier_policies" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">零稅率的預設原因</span>
            <select v-model="defaults.default_zero_tax_reason" data-testid="setup-default-zero-reason">
              <option value="">（不設定）</option>
              <option v-for="o in options.einvoice_zero_tax_reasons" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">零稅率的預設通關方式</span>
            <select v-model="defaults.default_customs_clearance_mark" data-testid="setup-default-customs">
              <option value="">（不設定）</option>
              <option v-for="o in options.einvoice_customs_marks" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="setup-defaults-save">儲存預設值</button></div>
        </form>
        <p v-for="n in notices.defaults ?? []" :key="n" class="ppage__ok" role="status" data-testid="setup-notice-defaults">{{ n }}</p>
        <p v-if="errors.defaults" class="ppage__error" role="alert" data-testid="setup-error-defaults">{{ errors.defaults }}</p>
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
.einv-step__missing {
  margin: 4px 0;
  padding-left: 1.2em;
  color: var(--danger);
}
.einv-step__confirm {
  font-weight: 600;
}
.ppage__section-head {
  flex-wrap: wrap;
}
</style>
