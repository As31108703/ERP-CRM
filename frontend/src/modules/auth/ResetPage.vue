<script setup lang="ts">
import { ref } from "vue";
import { RouterLink } from "vue-router";
import { accountPost, ApiError } from "../../api/client";
import { authErrorMessage, PASSWORD_MIN, passwordLongEnough } from "../../lib/authErrors";
import { clearLinkToken, peekLinkToken } from "../../lib/linkToken";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import "./auth.css";

/**
 * 重設密碼：權杖來自信件連結。成功後所有裝置都會被登出，請用新密碼重新登入。
 * （後端同時記住這台裝置，對前端是透明的。）
 */
const auth = useAuthStore();
const token = ref(peekLinkToken("reset-password"));
const password = ref("");
const confirm = ref("");
const busy = ref(false);
const done = ref(false);
const error = ref("");

async function submit(): Promise<void> {
  if (busy.value || !token.value) return;
  error.value = "";
  if (!passwordLongEnough(password.value)) {
    error.value = `密碼至少需要 ${PASSWORD_MIN} 個字元。`;
    return;
  }
  if (password.value !== confirm.value) {
    error.value = "兩次輸入的密碼不一樣，請再確認一次。";
    return;
  }
  busy.value = true;
  try {
    await accountPost(AUTH_API.reset, { token: token.value, password: password.value });
    clearLinkToken("reset-password");
    token.value = null;
    password.value = "";
    confirm.value = "";
    done.value = true;
    // 重設密碼會作廢這個帳號所有的工作階段（包括這個瀏覽器原本的登入）
    auth.clear();
  } catch (err) {
    error.value = authErrorMessage(err);
    if (err instanceof ApiError && err.code === "token_invalid") {
      clearLinkToken("reset-password");
      token.value = null;
    }
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="auth-card" data-testid="page-reset">
    <h1 class="auth-card__title">重設密碼</h1>
    <template v-if="done">
      <p class="auth-ok" role="status" data-testid="reset-done">密碼已更新。為了安全，所有裝置都已登出，請用新密碼重新登入。</p>
      <nav class="auth-links"><RouterLink to="/login">前往登入</RouterLink></nav>
    </template>
    <template v-else-if="!token">
      <p class="auth-error" role="alert" data-testid="reset-invalid">{{ error || "找不到重設資訊。請直接點信中的連結，或重新申請一次。" }}</p>
      <nav class="auth-links">
        <RouterLink to="/forgot-password">重新申請重設密碼</RouterLink>
        <RouterLink to="/login">回到登入</RouterLink>
      </nav>
    </template>
    <template v-else>
      <p class="auth-card__lead">設定一個新密碼，至少 {{ PASSWORD_MIN }} 個字元。</p>
      <form class="auth-form" novalidate @submit.prevent="submit">
        <label class="field">
          <span class="field__label">新密碼</span>
          <input v-model="password" type="password" autocomplete="new-password" required data-testid="reset-password" />
        </label>
        <label class="field">
          <span class="field__label">再輸入一次</span>
          <input v-model="confirm" type="password" autocomplete="new-password" required data-testid="reset-confirm" />
        </label>
        <p v-if="error" class="auth-error" role="alert" data-testid="reset-error">{{ error }}</p>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="reset-submit">
          {{ busy ? "更新中…" : "更新密碼" }}
        </button>
      </form>
    </template>
  </section>
</template>
