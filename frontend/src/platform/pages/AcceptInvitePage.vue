<script setup lang="ts">
import { toString as qrSvg } from "qrcode";
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../api/errors";
import "../../modules/auth/auth.css";
import { acceptInvite, acceptSetup, clearInviteToken, errorText, peekInviteToken } from "../platformApi";

/**
 * 接受營運人員的邀請（`/platform/accept-invite#token=…`）。權杖在 main.ts 已從網址移除、只存在記憶體。
 * 1. 先以 `POST /auth/accept/setup {token}` 取得兩步驟驗證的設定網址（不取用權杖），畫成 QR code；
 *    設定網址與金鑰只放在這個頁面的記憶體裡顯示一次，不存進瀏覽器，離開頁面或完成後就清掉。
 * 2. 設定密碼、顯示名稱（選填）並輸入驗證器上的第一組 6 位數字，`POST /auth/accept`。
 * 連結失效（410）時照登後端的訊息並清掉權杖。
 */
const token = ref(peekInviteToken());
const loading = ref(false);
const busy = ref(false);
const error = ref("");
const done = ref(false);

const email = ref("");
const roleLabel = ref("");
const setupUri = ref("");
const qrSrc = ref("");
const displayName = ref("");
const password = ref("");
const totp = ref("");

const manualSecret = computed(() => {
  try {
    return new URL(setupUri.value).searchParams.get("secret") ?? "";
  } catch {
    return "";
  }
});

function forgetSecret(): void {
  setupUri.value = "";
  qrSrc.value = "";
}

function fail(err: unknown): void {
  error.value = errorText(err);
  if (err instanceof ApiError && err.status === 410) {
    clearInviteToken();
    token.value = null;
    forgetSecret();
  }
}

onMounted(async () => {
  if (!token.value) return;
  loading.value = true;
  try {
    const res = await acceptSetup(token.value);
    email.value = res.email;
    roleLabel.value = res.role_label;
    setupUri.value = res.secret_uri;
    const svg = await qrSvg(res.secret_uri, { type: "svg", margin: 2, errorCorrectionLevel: "M" });
    qrSrc.value = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
  } catch (err) {
    fail(err);
  } finally {
    loading.value = false;
  }
});

onBeforeUnmount(forgetSecret);

async function submit(): Promise<void> {
  if (busy.value || !token.value) return;
  error.value = "";
  const code = totp.value.trim();
  if (!password.value || !/^\d{6}$/.test(code)) {
    error.value = "請設定密碼，並輸入驗證器上的 6 位數字。";
    return;
  }
  busy.value = true;
  try {
    const name = displayName.value.trim();
    await acceptInvite({ token: token.value, password: password.value, totp: code, ...(name ? { display_name: name } : {}) });
    clearInviteToken();
    token.value = null;
    forgetSecret();
    password.value = "";
    totp.value = "";
    done.value = true;
  } catch (err) {
    fail(err);
    totp.value = "";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-auth">
    <section class="auth-card" data-testid="platform-accept">
      <h1 class="auth-card__title">接受營運人員邀請</h1>

      <template v-if="done">
        <p class="auth-ok" role="status" data-testid="platform-accept-done">
          設定完成。請等驗證器換到下一組數字後，用 email、密碼與驗證碼登入。
        </p>
        <RouterLink :to="{ name: 'login' }" class="btn btn--primary" data-testid="platform-accept-login">前往登入</RouterLink>
      </template>

      <template v-else-if="!token">
        <p v-if="error" class="auth-error" role="alert" data-testid="platform-accept-error">{{ error }}</p>
        <p v-else class="auth-error" role="alert" data-testid="platform-accept-missing">
          這個連結不完整或已經用過了，請向平台管理員索取新的邀請。
        </p>
      </template>

      <template v-else>
        <p v-if="loading" class="auth-card__lead" role="status">讀取邀請中…</p>
        <template v-if="setupUri">
          <p class="auth-card__lead" data-testid="platform-accept-who">{{ email }}・{{ roleLabel }}</p>
          <ol class="pf-steps">
            <li>用手機的驗證器 App（例如 Google Authenticator、Microsoft Authenticator）掃描下方 QR code。</li>
            <li>設定密碼，並輸入 App 上顯示的 6 位數字。</li>
          </ol>
          <img :src="qrSrc" alt="兩步驟驗證設定用的 QR code" class="pf-qr" data-testid="platform-accept-qr" />
          <p v-if="manualSecret" class="field__hint">
            無法掃描的話，可以在 App 中手動輸入金鑰：<code class="num" data-testid="platform-accept-secret">{{ manualSecret }}</code>
          </p>
          <p class="field__hint">這組設定只會在這裡顯示一次；完成或離開這個頁面後就看不到了。</p>
          <form class="auth-form" novalidate @submit.prevent="submit">
            <label class="field">
              <span class="field__label">顯示名稱（選填）</span>
              <input v-model="displayName" type="text" autocomplete="name" maxlength="80" data-testid="platform-accept-name" />
              <span class="field__hint">公司的稽核紀錄會以這個名稱顯示支援人員；不填則用 email 的前半段。</span>
            </label>
            <label class="field">
              <span class="field__label">密碼</span>
              <input v-model="password" type="password" autocomplete="new-password" required data-testid="platform-accept-password" />
            </label>
            <label class="field">
              <span class="field__label">兩步驟驗證碼</span>
              <input
                v-model="totp"
                type="text"
                inputmode="numeric"
                autocomplete="one-time-code"
                maxlength="6"
                required
                data-testid="platform-accept-totp"
              />
            </label>
            <p v-if="error" class="auth-error" role="alert" data-testid="platform-accept-error">{{ error }}</p>
            <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="platform-accept-submit">
              {{ busy ? "設定中…" : "完成設定" }}
            </button>
          </form>
        </template>
        <p v-else-if="error" class="auth-error" role="alert" data-testid="platform-accept-error">{{ error }}</p>
      </template>
    </section>
  </div>
</template>

<style scoped>
.pf-auth {
  display: flex;
  justify-content: center;
  padding-top: var(--pad);
}
.pf-steps {
  margin: 0;
  padding-left: 1.2em;
  display: grid;
  gap: 4px;
}
.pf-qr {
  width: 200px;
  max-width: 100%;
  height: auto;
  background: #fff;
  justify-self: center;
}
.auth-card code {
  overflow-wrap: anywhere;
}
</style>
