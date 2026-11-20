<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { toString as qrSvg } from "qrcode";
import { accountPost, ApiError, setCsrf, setSessionId } from "../../api/client";
import { authErrorMessage, PASSWORD_MIN, passwordLongEnough, waitSeconds } from "../../lib/authErrors";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import "./auth.css";

/**
 * 帳號設定：個人資料（可修改顯示名稱）、修改密碼、兩步驟驗證、登出。
 * 改密碼與兩步驟驗證都要再輸入一次目前的密碼；連續輸錯 5 次會自動登出（後端作廢這個工作階段，
 * 下一個請求回 401，由路由導向登入頁）。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();
const account = computed(() => auth.account);

function reauthMessage(err: unknown): string {
  return authErrorMessage(err, "reauth");
}

// ── 顯示名稱 ──
const NAME_MAX = 100;
const nameEditing = ref(false);
const nameDraft = ref("");
const nameBusy = ref(false);
const nameError = ref("");
const nameDone = ref(false);

function startNameEdit(): void {
  nameDraft.value = account.value?.display_name ?? "";
  nameError.value = "";
  nameDone.value = false;
  nameEditing.value = true;
}

function cancelNameEdit(): void {
  nameEditing.value = false;
  nameError.value = "";
}

async function saveName(): Promise<void> {
  if (nameBusy.value) return;
  nameError.value = "";
  nameDone.value = false;
  const name = nameDraft.value.trim();
  if (!name) {
    nameError.value = "請填寫名字。";
    return;
  }
  if (name.length > NAME_MAX) {
    nameError.value = `名字最多 ${NAME_MAX} 個字。`;
    return;
  }
  nameBusy.value = true;
  try {
    await auth.updateDisplayName(name);
    nameEditing.value = false;
    nameDone.value = true;
  } catch (err) {
    nameError.value = authErrorMessage(err);
  } finally {
    nameBusy.value = false;
  }
}

// ── 修改密碼 ──
const pw = ref({ current: "", next: "", confirm: "" });
const pwBusy = ref(false);
const pwError = ref("");
const pwDone = ref(false);

async function changePassword(): Promise<void> {
  if (pwBusy.value) return;
  pwError.value = "";
  pwDone.value = false;
  if (!passwordLongEnough(pw.value.next)) {
    pwError.value = `新密碼至少需要 ${PASSWORD_MIN} 個字元。`;
    return;
  }
  if (pw.value.next !== pw.value.confirm) {
    pwError.value = "兩次輸入的新密碼不一樣，請再確認一次。";
    return;
  }
  pwBusy.value = true;
  try {
    const res = await accountPost<{ csrf: string; session_id?: unknown }>(AUTH_API.change, { current: pw.value.current, password: pw.value.next });
    // 改密碼會換新的 csrf 與工作階段，其他裝置都會被登出
    setCsrf(res.csrf);
    if (typeof res.session_id === "string") setSessionId(res.session_id);
    pw.value = { current: "", next: "", confirm: "" };
    pwDone.value = true;
  } catch (err) {
    pwError.value = reauthMessage(err);
  } finally {
    pwBusy.value = false;
  }
}

// ── 兩步驟驗證 ──
const totpPassword = ref("");
const totpCode = ref("");
const totpBusy = ref(false);
const totpError = ref("");
const setupUri = ref("");
const qrSrc = ref("");
/** 備用碼只在啟用成功的這一次顯示；按「我已保存」後從記憶體清掉，之後無法再看到。 */
const backupCodes = ref<string[]>([]);
const totpMessage = ref("");

const manualSecret = computed(() => {
  try {
    return new URL(setupUri.value).searchParams.get("secret") ?? "";
  } catch {
    return "";
  }
});

async function runTotp(call: () => Promise<void>): Promise<void> {
  if (totpBusy.value) return;
  totpBusy.value = true;
  totpError.value = "";
  totpMessage.value = "";
  try {
    await call();
  } catch (err) {
    totpError.value = reauthMessage(err);
    if (err instanceof ApiError && err.status === 429 && waitSeconds(err) === null) {
      totpError.value = "嘗試次數太多，請稍等一下再試。";
    }
  } finally {
    totpBusy.value = false;
  }
}

function startSetup(): Promise<void> {
  return runTotp(async () => {
    const res = await accountPost<{ secret_uri: string }>(AUTH_API.totpSetup, { password: totpPassword.value });
    setupUri.value = res.secret_uri;
    const svg = await qrSvg(res.secret_uri, { type: "svg", margin: 2, errorCorrectionLevel: "M" });
    qrSrc.value = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  });
}

function enable(): Promise<void> {
  return runTotp(async () => {
    const res = await accountPost<{ backup_codes: string[] }>(AUTH_API.totpEnable, {
      password: totpPassword.value,
      code: totpCode.value.trim(),
    });
    backupCodes.value = res.backup_codes;
    setupUri.value = "";
    qrSrc.value = "";
    totpPassword.value = "";
    totpCode.value = "";
    auth.updateAccount({ totp_enabled: true });
  });
}

function cancelSetup(): void {
  setupUri.value = "";
  qrSrc.value = "";
  totpCode.value = "";
  totpError.value = "";
}

function backupSaved(): void {
  backupCodes.value = [];
  totpMessage.value = "兩步驟驗證已開啟。之後登入時，除了密碼還要輸入驗證碼。";
}

function disable(): Promise<void> {
  return runTotp(async () => {
    await accountPost(AUTH_API.totpDisable, { password: totpPassword.value });
    totpPassword.value = "";
    auth.updateAccount({ totp_enabled: false });
    totpMessage.value = "兩步驟驗證已關閉。";
  });
}

// ── 登出 ──
const outBusy = ref(false);
const outError = ref("");

async function signOut(all: boolean): Promise<void> {
  if (outBusy.value) return;
  outBusy.value = true;
  outError.value = "";
  try {
    if (all) await auth.logoutAll();
    else await auth.logout();
    store.reset();
    await router.replace("/login");
  } catch (err) {
    outError.value = authErrorMessage(err);
  } finally {
    outBusy.value = false;
  }
}
</script>

<template>
  <section class="account-page" data-testid="page-account">
    <PageHead code="ACCOUNT" title="帳號設定" lead="管理你的登入方式與安全設定。這些設定跟著帳號走，與公司無關。" />
    <p class="field__hint">
      <RouterLink to="/account/invitations" data-testid="account-invitations-link">我的邀請</RouterLink>：查看並接受寄給你的公司或事務所邀請。
    </p>

    <div v-if="account" class="account-page__grid">
      <section class="auth-section" aria-labelledby="acc-profile">
        <h2 id="acc-profile" class="auth-section__title">個人資料</h2>
        <dl class="account-page__dl">
          <dt>名字</dt>
          <dd>
            <span data-testid="account-name">{{ account.display_name || "（未填寫）" }}</span>
            <button v-if="!nameEditing" type="button" class="btn btn--ghost account-page__edit" data-testid="name-edit" @click="startNameEdit">
              修改
            </button>
          </dd>
          <dt>Email</dt>
          <dd data-testid="account-email">{{ account.email }}</dd>
          <dt>信箱驗證</dt>
          <dd>{{ account.email_verified ? "已驗證" : "尚未驗證" }}</dd>
          <dt>兩步驟驗證</dt>
          <dd>{{ account.totp_enabled ? "已開啟" : "未開啟" }}</dd>
        </dl>
        <form v-if="nameEditing" class="auth-form" novalidate data-testid="name-form" @submit.prevent="saveName">
          <label class="field">
            <span class="field__label">新的名字（同事在成員清單與操作紀錄裡會看到）</span>
            <input v-model="nameDraft" type="text" autocomplete="name" :maxlength="NAME_MAX + 20" data-testid="name-input" />
          </label>
          <div class="auth-links">
            <button type="submit" class="btn btn--primary" :disabled="nameBusy" data-testid="name-save">
              {{ nameBusy ? "儲存中…" : "儲存" }}
            </button>
            <button type="button" class="btn btn--ghost" :disabled="nameBusy" @click="cancelNameEdit">取消</button>
          </div>
        </form>
        <p v-if="nameError" class="auth-error" role="alert" data-testid="name-error">{{ nameError }}</p>
        <p v-if="nameDone" class="auth-ok" role="status" data-testid="name-done">名字已更新。</p>
      </section>

      <section class="auth-section" aria-labelledby="acc-password">
        <h2 id="acc-password" class="auth-section__title">修改密碼</h2>
        <p class="field__hint">改好之後，其他裝置上的登入都會被登出。</p>
        <form class="auth-form" novalidate @submit.prevent="changePassword">
          <label class="field">
            <span class="field__label">目前的密碼</span>
            <input v-model="pw.current" type="password" autocomplete="current-password" data-testid="pw-current" />
          </label>
          <label class="field">
            <span class="field__label">新密碼（至少 {{ PASSWORD_MIN }} 個字元）</span>
            <input v-model="pw.next" type="password" autocomplete="new-password" data-testid="pw-next" />
          </label>
          <label class="field">
            <span class="field__label">再輸入一次新密碼</span>
            <input v-model="pw.confirm" type="password" autocomplete="new-password" data-testid="pw-confirm" />
          </label>
          <p v-if="pwError" class="auth-error" role="alert" data-testid="pw-error">{{ pwError }}</p>
          <p v-if="pwDone" class="auth-ok" role="status" data-testid="pw-done">密碼已更新，其他裝置都已登出。</p>
          <button type="submit" class="btn btn--primary" :disabled="pwBusy" data-testid="pw-submit">
            {{ pwBusy ? "更新中…" : "更新密碼" }}
          </button>
        </form>
      </section>

      <section class="auth-section" aria-labelledby="acc-totp" data-testid="totp-section">
        <h2 id="acc-totp" class="auth-section__title">兩步驟驗證</h2>

        <template v-if="backupCodes.length">
          <p class="auth-ok" role="status">兩步驟驗證已開啟。</p>
          <p>
            以下是 {{ backupCodes.length }} 組備用碼，手機不在身邊時可以用來登入，每組只能用一次。
            <strong>這些備用碼只會顯示這一次</strong>，請抄下來或存到安全的地方。
          </p>
          <ol class="account-page__codes num" data-testid="backup-codes">
            <li v-for="code in backupCodes" :key="code">{{ code }}</li>
          </ol>
          <button type="button" class="btn btn--primary" data-testid="backup-done" @click="backupSaved">我已經保存好了</button>
        </template>

        <template v-else-if="account.totp_enabled">
          <p>已開啟。登入時除了密碼，還要輸入驗證器上的 6 位數字。</p>
          <form class="auth-form" novalidate @submit.prevent="disable">
            <label class="field">
              <span class="field__label">輸入目前的密碼以關閉</span>
              <input v-model="totpPassword" type="password" autocomplete="current-password" data-testid="totp-password" />
            </label>
            <button type="submit" class="btn btn--danger" :disabled="totpBusy" data-testid="totp-disable">關閉兩步驟驗證</button>
          </form>
        </template>

        <template v-else-if="setupUri">
          <ol class="account-page__steps">
            <li>用手機的驗證器 App（例如 Google Authenticator、Microsoft Authenticator）掃描下方 QR code。</li>
            <li>輸入 App 上顯示的 6 位數字，按「確認並開啟」。</li>
          </ol>
          <img :src="qrSrc" alt="兩步驟驗證設定用的 QR code" class="account-page__qr" data-testid="totp-qr" />
          <p v-if="manualSecret" class="field__hint">
            無法掃描的話，可以在 App 中手動輸入金鑰：<code class="num" data-testid="totp-secret">{{ manualSecret }}</code>
          </p>
          <form class="auth-form" novalidate @submit.prevent="enable">
            <label class="field">
              <span class="field__label">驗證碼</span>
              <input
                v-model="totpCode"
                type="text"
                inputmode="numeric"
                autocomplete="one-time-code"
                maxlength="6"
                data-testid="totp-code"
              />
            </label>
            <div class="auth-links">
              <button type="submit" class="btn btn--primary" :disabled="totpBusy" data-testid="totp-enable">確認並開啟</button>
              <button type="button" class="btn btn--ghost" :disabled="totpBusy" @click="cancelSetup">取消</button>
            </div>
          </form>
        </template>

        <template v-else>
          <p>開啟後，登入時除了密碼還要輸入手機驗證器上的數字，就算密碼外流，別人也登不進來。</p>
          <form class="auth-form" novalidate @submit.prevent="startSetup">
            <label class="field">
              <span class="field__label">輸入目前的密碼以開始設定</span>
              <input v-model="totpPassword" type="password" autocomplete="current-password" data-testid="totp-password" />
            </label>
            <button type="submit" class="btn btn--primary" :disabled="totpBusy" data-testid="totp-setup">開始設定</button>
          </form>
        </template>

        <p v-if="totpError" class="auth-error" role="alert" data-testid="totp-error">{{ totpError }}</p>
        <p v-if="totpMessage" class="auth-ok" role="status" data-testid="totp-message">{{ totpMessage }}</p>
      </section>

      <section class="auth-section" aria-labelledby="acc-logout">
        <h2 id="acc-logout" class="auth-section__title">登出</h2>
        <p class="field__hint">在別人的電腦登入過、或手機遺失時，可以一次登出所有裝置。</p>
        <p v-if="outError" class="auth-error" role="alert">{{ outError }}</p>
        <div class="auth-links">
          <button type="button" class="btn" :disabled="outBusy" data-testid="logout" @click="signOut(false)">登出這台裝置</button>
          <button type="button" class="btn btn--danger" :disabled="outBusy" data-testid="logout-all" @click="signOut(true)">
            登出所有裝置（包括這台）
          </button>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.account-page__grid {
  display: grid;
  gap: var(--gap);
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr));
  align-items: start;
}
.account-page__dl {
  display: grid;
  grid-template-columns: max-content 1fr;
  gap: 6px 16px;
  margin: 0;
}
.account-page__dl dt {
  color: var(--ink-dim);
}
.account-page__dl dd {
  margin: 0;
  overflow-wrap: anywhere;
}
.account-page__edit {
  margin-left: 8px;
  padding: 2px 10px;
}
.account-page__qr {
  width: 200px;
  height: 200px;
  /* QR code 需要白底才掃得到，深色主題也一樣 */
  background: #ffffff;
  padding: 4px;
}
.account-page__codes {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 4px 16px;
  margin: 0;
  padding-left: 1.5em;
  font-size: 1rem;
}
.account-page__steps {
  margin: 0;
  padding-left: 1.25em;
}
code {
  overflow-wrap: anywhere;
}
</style>
