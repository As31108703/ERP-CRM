<script setup lang="ts">
import { ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { ApiError } from "../../api/client";
import { authErrorMessage, PASSWORD_MIN, passwordLongEnough } from "../../lib/authErrors";
import { clearLinkToken, peekLinkToken } from "../../lib/linkToken";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import "./auth.css";

/**
 * 接受邀請：權杖來自信件連結（只存在記憶體，先去登入再回來仍可使用）。
 * - 已登入：按「加入公司」接受邀請。登入的 email 與邀請不同時（403），請對方換帳號登入。
 * - 未登入：可以先登入再接受，或直接設定密碼建立帳號（以邀請建立帳號）。
 *   這個 email 已經有帳號時（409 account_exists），請對方登入後再接受。
 * - 邀請已過期、已作廢或已使用（410）：請對方向公司索取新的邀請。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const token = ref(peekLinkToken("accept-invite"));
const busy = ref(false);
const error = ref("");
const mismatch = ref(false);
const accountExists = ref(false);
const displayName = ref("");
const password = ref("");

const loginTarget = { path: "/login", query: { redirect: "/accept-invite" } };

function fail(err: unknown): void {
  error.value = authErrorMessage(err);
  if (!(err instanceof ApiError)) return;
  if (err.status === 410) {
    clearLinkToken("accept-invite");
    token.value = null;
  }
  mismatch.value = err.status === 403;
  accountExists.value = err.code === "account_exists";
}

async function enter(): Promise<void> {
  clearLinkToken("accept-invite");
  store.reset();
  await router.replace("/");
}

async function accept(): Promise<void> {
  if (busy.value || !token.value) return;
  busy.value = true;
  error.value = "";
  try {
    await auth.acceptInvitation(token.value);
    await enter();
  } catch (err) {
    fail(err);
  } finally {
    busy.value = false;
  }
}

async function signup(): Promise<void> {
  if (busy.value || !token.value) return;
  error.value = "";
  accountExists.value = false;
  if (!passwordLongEnough(password.value)) {
    error.value = `密碼至少需要 ${PASSWORD_MIN} 個字元。`;
    return;
  }
  busy.value = true;
  try {
    await auth.signupWithInvitation(token.value, password.value, displayName.value.trim());
    password.value = "";
    await enter();
  } catch (err) {
    fail(err);
  } finally {
    busy.value = false;
  }
}

async function switchAccount(): Promise<void> {
  await auth.logout().catch(() => undefined);
  mismatch.value = false;
  error.value = "";
  await router.push(loginTarget);
}
</script>

<template>
  <section class="auth-card" data-testid="page-accept-invite">
    <h1 class="auth-card__title">接受邀請</h1>

    <template v-if="!token">
      <p class="auth-error" role="alert" data-testid="invite-invalid">
        {{ error || "找不到邀請資訊。請直接點邀請信中的連結；如果已經點過，請向公司索取新的邀請。" }}
      </p>
      <nav class="auth-links">
        <RouterLink :to="auth.isAuthenticated ? '/' : '/login'">{{ auth.isAuthenticated ? "回到首頁" : "前往登入" }}</RouterLink>
      </nav>
    </template>

    <template v-else-if="auth.isAuthenticated">
      <p class="auth-card__lead">
        你目前以 <strong>{{ auth.account?.email }}</strong> 登入。按下「加入公司」就會成為這家公司的成員。
      </p>
      <p v-if="error" class="auth-error" role="alert" data-testid="invite-error">{{ error }}</p>
      <div class="auth-links">
        <button type="button" class="btn btn--primary" :disabled="busy" data-testid="invite-accept" @click="accept">
          {{ busy ? "加入中…" : "加入公司" }}
        </button>
        <button v-if="mismatch" type="button" class="btn" data-testid="invite-switch-account" @click="switchAccount">
          登出並改用其他帳號
        </button>
      </div>
    </template>

    <template v-else>
      <p class="auth-card__lead">你收到了一家公司的邀請。已經有帳號的話請先登入；第一次使用的話，設定名字與密碼就能加入。</p>
      <p v-if="error" class="auth-error" role="alert" data-testid="invite-error">{{ error }}</p>
      <RouterLink :to="loginTarget" class="btn" :class="{ 'btn--primary': accountExists }" data-testid="invite-login">
        我已經有帳號，先登入
      </RouterLink>
      <form v-if="!accountExists" class="auth-form" novalidate @submit.prevent="signup">
        <label class="field">
          <span class="field__label">你的名字</span>
          <input v-model="displayName" type="text" autocomplete="name" maxlength="100" required data-testid="invite-name" />
        </label>
        <label class="field">
          <span class="field__label">設定密碼</span>
          <input v-model="password" type="password" autocomplete="new-password" required data-testid="invite-password" />
          <span class="field__hint">至少 {{ PASSWORD_MIN }} 個字元。</span>
        </label>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="invite-signup">
          {{ busy ? "建立中…" : "建立帳號並加入" }}
        </button>
      </form>
    </template>
  </section>
</template>
