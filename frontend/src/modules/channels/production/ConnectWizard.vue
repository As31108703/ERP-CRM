<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { ApiError } from "../../../api/client";
import type { ChnAccount, ChnEnvironment, ChnPlatform, EinvChannelMode } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import { fetchChannelModes } from "../../einvoice/production/api";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage, staleAfter } from "../../shared/production/errors";
import "../../shared/production/erp.css";
import { CHANNELS_PATH, CHN_API, CONNECTION_HELP, fetchAccounts, fetchEnvironment, fetchPlatforms } from "./channelsApi";

/**
 * 通路連線精靈（`/erp/channels/connect/:kind?`）：選平台 → 賣場資料（子專案 2 的
 * `channel_account.create`）→ 連線方式 → 發票（子專案 4 的 `einvoice.channel_mode.update`）→ 完成。
 *
 * - 平台、能力（`capabilities`）、報表名稱（`file_kinds`）與憑證欄位（`credential_fields`）都來自
 *   `GET /api/v1/channels/platforms`；可選的連線方式由能力決定（蝦皮只有「上傳報表」）。
 * - 「去哪裡下載報表」「前置作業」「去哪裡找這個值」是產品文字（裁定 R-25，SP4 精靈 `HELP` 的先例），
 *   以平台種類為鍵；沒有寫到的平台照樣可以完成，只是少了說明。
 * - 憑證欄位一律是密碼欄，送出前就清空（`PUT …/credentials`，不存成未確認的操作）；成功後重新讀取，
 *   只顯示「已設定（末四碼 {last4}）」。固定對外 IP 來自 `GET …/environment`，沒有時寫「部署時會提供固定 IP」。
 */
const route = useRoute();
const store = useWorkspaceStore();
const { can, canOpen } = usePermissions();

const STEPS = [
  { key: "platform", label: "選平台" },
  { key: "shop", label: "賣場資料" },
  { key: "connection", label: "連線方式" },
  { key: "invoice", label: "發票" },
  { key: "done", label: "完成" },
] as const;
type StepKey = (typeof STEPS)[number]["key"];
const step = ref<StepKey>("platform");
const stepIndex = computed(() => STEPS.findIndex((s) => s.key === step.value));

/** 各平台的報表下載說明（產品文字）。 */
const REPORT_HELP: Record<string, { report: string; where: string }[]> = {
  shopee: [
    { report: "訂單報表", where: "蝦皮賣家中心 →『我的銷售』→ 右上角『匯出』，選好訂單成立日期後下載。每天或每次出貨前上傳一次。" },
    { report: "撥款報表", where: "蝦皮賣家中心 →『我的進帳』→ 下載『進帳報表』。撥款報表請到『撥款對帳』頁上傳，不要丟進通路頁。" },
  ],
  momo_store: [{ report: "E106 訂單總覽", where: "mo店+ 商店後台 →『訂單管理』→『E106 訂單總覽』→ 匯出 Excel。" }],
  momo_supplier: [{ report: "訂單報表", where: "momo 供應商後台 →『訂單管理』→ 匯出訂單明細。" }],
  pchome_24h: [{ report: "廠商訂單報表", where: "PChome 24h 廠商後台 →『訂單查詢』→ 匯出訂單。" }],
};

/** 串接平台 API 之前要先做的事（產品文字；`{ip}` 換成固定對外 IP）。 */
const PREREQ: Record<string, string[]> = {
  momo_supplier: ["請先在 momo 後台 H1112 登記這個 IP：{ip}", "準備好供應商編號、主帳號密碼與 OTP 序號末三碼。"],
  pchome_24h: ["請先向 PChome 24h 廠商窗口申請 API 串接，並登記這個 IP：{ip}", "申請通過後，廠商後台會提供 Vendor ID、Encrypt Key 與 Encrypt IV。"],
};

/** 每個憑證欄位去哪裡找（產品文字，鍵是「平台.欄位」）。 */
const WHERE: Record<string, string> = {
  "momo_supplier.vendor_code": "登入 momo 供應商後台時用的供應商編號。",
  "momo_supplier.password": "momo 供應商後台主帳號的密碼。",
  "momo_supplier.otp_last3": "momo 寄來的 OTP 卡片上序號的最後三碼。",
  "pchome_24h.vendor_id": "PChome 24h 廠商後台 →『API 設定』裡的 Vendor ID。",
  "pchome_24h.encrypt_key": "同一頁的 Encrypt Key（只在申請通過時給一次，請向窗口索取）。",
  "pchome_24h.encrypt_iv": "同一頁的 Encrypt IV。",
};

const platforms = ref<ChnPlatform[]>([]);
const platformsLoaded = ref(false);
const loadError = ref("");
const kind = ref("");
const platform = computed(() => platforms.value.find((p) => p.kind === kind.value) ?? null);
const env = ref<ChnEnvironment | null>(null);

// ---- 選平台 ----
function choose(k: string): void {
  kind.value = k;
  step.value = "shop";
}

// ---- 賣場資料 ----
const shop = reactive({ display_name: "", external_shop_id: "" });
const shopError = ref("");
const account = ref<ChnAccount | null>(null);
const accountId = ref("");

async function reloadAccount(): Promise<void> {
  try {
    account.value = (await fetchAccounts()).find((a) => a.channel_account_id === accountId.value) ?? null;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

async function createShop(): Promise<void> {
  if (store.busy || !platform.value) return;
  shopError.value = "";
  if (!shop.display_name.trim()) {
    shopError.value = "請填賣場名稱。";
    return;
  }
  const body = { kind: platform.value.kind, display_name: shop.display_name.trim(), external_shop_id: shop.external_shop_id.trim() || null };
  const res = await store.run("POST", CHN_API.salesAccounts, body, { localError: true });
  if (res === null || !res.result) {
    shopError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  accountId.value = res.result;
  await reloadAccount();
  connection.value = account.value?.connection ?? "file";
  step.value = "connection";
  if (platform.value.credential_fields) void loadEnvironment();
}

// ---- 連線方式 ----
/** 可以選的連線方式與名稱都來自後端平台的 `connections`；前端只補一句說明（產品文字）。 */
const choices = computed(() => (platform.value?.connections ?? []).map((c) => ({ value: c.value, title: c.label, explain: CONNECTION_HELP[c.value] ?? "" })));
const connection = ref("file");
const connectionError = ref("");
const reportHelp = computed(() => REPORT_HELP[kind.value] ?? []);
const prereq = computed(() => (PREREQ[kind.value] ?? []).map((line) => line.replace("{ip}", env.value?.egress_ip || "部署時會提供固定 IP")));
const credValues = reactive<Record<string, string>>({});
const credError = ref("");
const credRetype = ref(false);
const credNotice = ref("");
/** 每一欄都要填（只檢查不是空白；值照輸入原樣送出，不去頭尾空白，密碼可能本來就有空白）。 */
const canSaveCred = computed(() => !store.busy && (platform.value?.credential_fields ?? []).every((f) => (credValues[f.key] ?? "").trim() !== ""));
/** 賣場編號是否必填：後端平台資料的 `shop_id_required`（子專案 2 的同一條規則），只影響標示，最後仍由後端檢查。 */
const shopIdRequired = computed(() => platform.value?.shop_id_required ?? true);

async function loadEnvironment(): Promise<void> {
  try {
    env.value = await fetchEnvironment();
  } catch {
    env.value = null;
  }
}

function clearCredentials(): void {
  for (const k of Object.keys(credValues)) credValues[k] = "";
}

async function saveCredentials(): Promise<void> {
  const fields = platform.value?.credential_fields;
  if (!fields || !canSaveCred.value) return;
  credError.value = "";
  credNotice.value = "";
  credRetype.value = false;
  const values = Object.fromEntries(fields.map((f) => [f.key, credValues[f.key] ?? ""]));
  // 送出前就清空：值不留在畫面上
  clearCredentials();
  const res = await store.run("PUT", CHN_API.credentials(accountId.value), { values }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    credError.value = err ? erpErrorMessage(err) : store.error;
    // 結果不明時不會留著重送：請使用者重新輸入
    credRetype.value = err !== null && (!(err instanceof ApiError) || err.status === 0 || err.status >= 500);
    return;
  }
  await reloadAccount();
  credNotice.value = "憑證已儲存。";
}

async function nextFromConnection(): Promise<void> {
  if (store.busy) return;
  connectionError.value = "";
  const current = account.value?.connection ?? "file";
  if (connection.value !== current) {
    const res = await store.run("PATCH", CHN_API.connection(accountId.value), { connection: connection.value }, { recordVersion: account.value?.row_version ?? 0, localError: true });
    if (res === null) {
      connectionError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
      await reloadAccount();
      return;
    }
    await reloadAccount();
  }
  step.value = "invoice";
  void loadMode();
}

// ---- 發票 ----
const einvoiceOn = computed(() => Boolean(store.companyView?.modules.includes("einvoice")) && can("einvoice:read"));
const mode = ref<EinvChannelMode | null>(null);
const modeLoaded = ref(false);
const modeChoice = ref("");
const modeError = ref("");

async function loadMode(): Promise<void> {
  modeLoaded.value = false;
  modeError.value = "";
  if (!einvoiceOn.value) {
    modeLoaded.value = true;
    return;
  }
  try {
    mode.value = (await fetchChannelModes()).find((m) => m.channel_account_id === accountId.value) ?? null;
    modeChoice.value = mode.value?.upcoming?.mode ?? mode.value?.mode ?? "";
  } catch (err) {
    modeError.value = erpErrorMessage(err);
  } finally {
    modeLoaded.value = true;
  }
}

async function saveMode(): Promise<void> {
  const m = mode.value;
  if (!m || store.busy || !modeChoice.value) return;
  modeError.value = "";
  if (modeChoice.value !== (m.upcoming?.mode ?? m.mode)) {
    const res = await store.run("POST", CHN_API.channelModes, { channel_account_id: accountId.value, invoice_mode: modeChoice.value }, { localError: true });
    if (res === null) {
      const err = store.lastError;
      const message = err ? erpErrorMessage(err) : store.error;
      // 被拒絕（例如發票模式在別處已經改了）：重新讀取一次，訊息留著
      if (staleAfter(err)) await loadMode();
      modeError.value = message;
      return;
    }
  }
  step.value = "done";
}

function back(): void {
  // 賣場建立後不回到前兩步（帳號已經建好，修改請到通路帳號頁）
  if (step.value === "shop") step.value = "platform";
  else if (step.value === "invoice") step.value = "connection";
}

onMounted(async () => {
  try {
    platforms.value = await fetchPlatforms();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    platformsLoaded.value = true;
  }
  const wanted = typeof route.params.kind === "string" ? route.params.kind : "";
  if (wanted && platforms.value.some((p) => p.kind === wanted)) choose(wanted);
});
onBeforeUnmount(clearCredentials);
</script>

<template>
  <div class="ppage" data-testid="page-channel-connect">
    <PageHead code="CHN" title="新增通路" lead="一步一步把平台賣場接進來：選平台、填賣場資料、選連線方式、設定發票。">
      <RouterLink :to="CHANNELS_PATH" class="btn btn--ghost">回通路頁</RouterLink>
    </PageHead>

    <ol class="chn-steps" aria-label="步驟">
      <li v-for="(s, i) in STEPS" :key="s.key" class="chn-steps__item" :class="{ 'chn-steps__item--on': i === stepIndex, 'chn-steps__item--done': i < stepIndex }" :aria-current="i === stepIndex ? 'step' : undefined">
        <span class="chn-steps__n">{{ i + 1 }}</span>{{ s.label }}
      </li>
    </ol>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>

    <!-- 1. 選平台 -->
    <section v-if="step === 'platform'" class="ppage__section" data-testid="wizard-platform">
      <h2 class="ppage__section-title">要接哪個平台？</h2>
      <p v-if="!platformsLoaded" class="ppage__meta" role="status">讀取中…</p>
      <div class="chn-choices">
        <button v-for="p in platforms" :key="p.kind" type="button" class="chn-choice" :data-testid="`wizard-kind-${p.kind}`" @click="choose(p.kind)">
          <span class="chn-choice__title">{{ p.kind_label }}</span>
          <span v-if="p.file_kinds.length" class="chn-choice__sub">可上傳：{{ p.file_kinds.map((f) => f.label).join("、") }}</span>
        </button>
      </div>
    </section>

    <!-- 2. 賣場資料 -->
    <section v-else-if="step === 'shop' && platform" class="ppage__section" data-testid="wizard-shop">
      <h2 class="ppage__section-title">{{ platform.kind_label }}的賣場資料</h2>
      <form class="ppage__form chn-form" novalidate data-testid="wizard-shop-form" @submit.prevent="createShop">
        <label class="field">
          <span class="field__label">賣場名稱 *</span>
          <input v-model="shop.display_name" type="text" maxlength="100" data-testid="wizard-shop-name" />
          <span class="field__hint">自己認得的名字，例如「蝦皮主店」。</span>
        </label>
        <label class="field">
          <span class="field__label" data-testid="wizard-shop-id-label">平台的賣場編號{{ shopIdRequired ? " *" : "（可以不填）" }}</span>
          <input v-model="shop.external_shop_id" type="text" maxlength="100" data-testid="wizard-shop-id" />
          <span class="field__hint">平台後台看得到的賣場或店鋪編號；同一個賣場不能重複建立。</span>
        </label>
        <p v-if="shopError" class="ppage__error" role="alert" data-testid="wizard-shop-error">{{ shopError }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="wizard-shop-save">建立賣場，下一步</button>
          <button type="button" class="btn" @click="back">上一步</button>
        </div>
      </form>
    </section>

    <!-- 3. 連線方式 -->
    <section v-else-if="step === 'connection' && platform" class="ppage__section" data-testid="wizard-connection">
      <h2 class="ppage__section-title">訂單怎麼進來？</h2>
      <p v-if="!choices.length" class="ppage__meta" data-testid="wizard-no-choice">
        {{ platform.kind_label }}用開放 API 串接，請把開發者頁交給官網工程師建立金鑰。
        <RouterLink v-if="canOpen('erp-developer')" to="/erp/developer">打開開發者頁</RouterLink>
      </p>
      <fieldset v-else class="ppage__checks chn-conn">
        <legend>連線方式</legend>
        <label v-for="c in choices" :key="c.value" class="ppage__check chn-conn__item">
          <input v-model="connection" type="radio" name="chn-connection" :value="c.value" :data-testid="`wizard-connection-${c.value}`" />
          <span><strong>{{ c.title }}</strong><span class="chn-conn__explain">{{ c.explain }}</span></span>
        </label>
      </fieldset>
      <p v-if="choices.length === 1" class="ppage__meta" data-testid="wizard-only-choice">{{ platform.platform_name }}目前只能用「{{ choices[0].title }}」的方式連線。</p>

      <div v-if="connection === 'file' && reportHelp.length" class="chn-help" data-testid="wizard-reports">
        <h3 class="chn-help__title">要下載哪些報表</h3>
        <ol class="chn-help__list">
          <li v-for="r in reportHelp" :key="r.report" :data-testid="`wizard-report`"><strong>{{ r.report }}</strong>：{{ r.where }}</li>
        </ol>
        <p v-if="platform.file_kinds.length" class="ppage__meta">系統認得的報表：{{ platform.file_kinds.map((f) => f.label).join("、") }}</p>
      </div>

      <div v-if="platform.credential_fields" class="chn-help" data-testid="wizard-credentials">
        <h3 class="chn-help__title">串接平台 API</h3>
        <ul v-if="prereq.length" class="chn-help__list" data-testid="wizard-prereq">
          <li v-for="line in prereq" :key="line">{{ line }}</li>
        </ul>
        <p class="ppage__meta" data-testid="wizard-cred-status">
          目前的憑證：{{ account?.credential?.configured ? `已設定（末四碼 ${account.credential.last4 ?? "—"}）` : "尚未設定" }}
        </p>
        <form class="ppage__form chn-form" novalidate autocomplete="off" data-testid="wizard-cred-form" @submit.prevent="saveCredentials">
          <label v-for="f in platform.credential_fields" :key="f.key" class="field">
            <span class="field__label">{{ f.label }}（重新輸入才會更新）</span>
            <input v-model="credValues[f.key]" type="password" maxlength="200" autocomplete="new-password" spellcheck="false" :data-testid="`wizard-cred-${f.key}`" />
            <span v-if="WHERE[`${kind}.${f.key}`]" class="field__hint">去哪裡找：{{ WHERE[`${kind}.${f.key}`] }}</span>
          </label>
          <div class="ppage__actions">
            <button type="submit" class="btn" :disabled="!canSaveCred" data-testid="wizard-cred-save">儲存憑證</button>
          </div>
        </form>
        <p v-if="credNotice" class="ppage__ok" role="status">{{ credNotice }}</p>
        <p v-if="credError" class="ppage__error" role="alert" data-testid="wizard-cred-error">{{ credError }}</p>
        <p v-if="credRetype" class="ppage__error" role="alert" data-testid="wizard-cred-retype">憑證沒有確定存好，請重新輸入每一欄再儲存一次。</p>
      </div>

      <p v-if="connectionError" class="ppage__error" role="alert" data-testid="wizard-connection-error">{{ connectionError }}</p>
      <div class="ppage__actions">
        <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="wizard-connection-next" @click="nextFromConnection">下一步</button>
      </div>
    </section>

    <!-- 4. 發票 -->
    <section v-else-if="step === 'invoice'" class="ppage__section" data-testid="wizard-invoice">
      <h2 class="ppage__section-title">這個通路的發票由誰開？</h2>
      <p v-if="!modeLoaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!einvoiceOn" class="ppage__meta" data-testid="wizard-invoice-off">公司還沒有啟用電子發票，之後啟用時再到「通路發票模式」設定。</p>
      <p v-else-if="modeError" class="ppage__error" role="alert" data-testid="wizard-invoice-error">{{ modeError }}</p>
      <template v-else-if="mode">
        <p class="ppage__meta">目前：{{ mode.mode_label }}（{{ mode.issuer_label ?? mode.responsibility_label }}）</p>
        <fieldset v-if="mode.actions.update" class="ppage__checks">
          <legend>發票模式</legend>
          <label v-for="o in mode.options" :key="o.mode" class="ppage__check">
            <input v-model="modeChoice" type="radio" name="chn-invoice-mode" :value="o.mode" :data-testid="`wizard-mode-${o.mode}`" />
            {{ o.label }}
          </label>
        </fieldset>
      </template>
      <p v-else class="ppage__meta">這個通路的發票模式可以之後在「通路發票模式」頁設定。</p>
      <div class="ppage__actions">
        <button v-if="mode?.actions.update" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="wizard-invoice-save" @click="saveMode">儲存，完成</button>
        <button v-else type="button" class="btn btn--primary" data-testid="wizard-invoice-skip" @click="step = 'done'">下一步</button>
        <button type="button" class="btn" @click="back">上一步</button>
      </div>
    </section>

    <!-- 5. 完成 -->
    <section v-else-if="step === 'done'" class="ppage__section" data-testid="wizard-done">
      <h2 class="ppage__section-title">完成</h2>
      <p>已接上 {{ account?.display_name ?? shop.display_name }}。{{ connection === "file" ? "接下來到通路頁上傳平台報表。" : "系統會定時抓單，結果在通路頁。" }}</p>
      <div class="ppage__actions">
        <RouterLink :to="CHANNELS_PATH" class="btn btn--primary" data-testid="wizard-finish">回通路頁</RouterLink>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-steps {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
}
.chn-steps__item {
  display: flex;
  gap: 6px;
  align-items: center;
  color: var(--ink-dim);
  font-size: 0.9rem;
}
.chn-steps__item--on {
  color: inherit;
  font-weight: 700;
}
.chn-steps__n {
  display: inline-grid;
  place-items: center;
  width: 1.5em;
  height: 1.5em;
  border: 1px solid currentColor;
  border-radius: 50%;
  font-size: 0.8rem;
}
.chn-steps__item--done .chn-steps__n {
  background: var(--line);
}
.chn-choices {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: 10px;
}
.chn-choice {
  display: grid;
  gap: 4px;
  text-align: left;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  cursor: pointer;
}
.chn-choice__title {
  font-weight: 700;
}
.chn-choice__sub {
  font-size: 0.8rem;
  color: var(--ink-dim);
}
.chn-form {
  max-width: 560px;
}
.chn-conn {
  display: grid;
  gap: 8px;
}
.chn-conn__item {
  align-items: flex-start;
}
.chn-conn__explain {
  display: block;
  font-size: 0.85rem;
  color: var(--ink-dim);
}
.chn-help {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.chn-help__title {
  margin: 0;
  font-size: 0.95rem;
}
.chn-help__list {
  margin: 0;
  padding-left: 1.2em;
  display: grid;
  gap: 4px;
  overflow-wrap: anywhere;
}
@media (max-width: 760px) {
  .chn-choices {
    grid-template-columns: 1fr;
  }
}
</style>
