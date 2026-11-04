<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";
import { accountPost, ApiError } from "../../api/client";
import { authErrorMessage, PASSWORD_MIN, passwordLongEnough } from "../../lib/authErrors";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import "./auth.css";

/**
 * 註冊（只在雲端版）：送出後一律顯示「驗證信已寄出」，不透露這個 email 是否已經有帳號
 * （後端也一律回 202）。自架版沒有註冊，成員透過邀請連結加入。
 */
const auth = useAuthStore();
const email = ref("");
const displayName = ref("");
const password = ref("");
const busy = ref(false);
const error = ref("");
const sent = ref(false);
const sentTo = ref("");

const tooShort = computed(() => password.value.length > 0 && !passwordLongEnough(password.value));

async function submit(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  if (!passwordLongEnough(password.value)) {
    error.value = `密碼至少需要 ${PASSWORD_MIN} 個字元。`;
    return;
  }
  busy.value = true;
  try {
    await accountPost(AUTH_API.register, {
      email: email.value.trim(),
      password: password.value,
      display_name: displayName.value.trim(),
    });
    sentTo.value = email.value.trim();
    password.value = "";
    sent.value = true;
  } catch (err) {
    error.value =
      err instanceof ApiError && err.status === 404
        ? "這個系統沒有開放自行註冊，請向公司負責人索取邀請連結。"
        : authErrorMessage(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="auth-card" data-testid="page-register">
    <h1 class="auth-card__title">註冊帳號</h1>
    <template v-if="sent">
      <p class="auth-ok" role="status" data-testid="register-sent">
        驗證信已寄到 <strong>{{ sentTo }}</strong>，請到信箱點信中的連結完成驗證，之後就能登入。
      </p>
      <p class="auth-card__lead">沒收到信？請看看垃圾郵件匣，或稍等幾分鐘再重新註冊一次。</p>
      <nav class="auth-links"><RouterLink to="/login">回到登入</RouterLink></nav>
    </template>
    <template v-else-if="!auth.canRegister">
      <p class="auth-card__lead" data-testid="register-closed">這個系統沒有開放自行註冊，請向公司負責人索取邀請連結。</p>
      <nav class="auth-links"><RouterLink to="/login">回到登入</RouterLink></nav>
    </template>
    <template v-else>
      <p class="auth-card__lead">填好以下資料，我們會寄一封驗證信給你。</p>
      <form class="auth-form" novalidate @submit.prevent="submit">
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="email" type="email" autocomplete="email" required data-testid="register-email" />
        </label>
        <label class="field">
          <span class="field__label">你的名字</span>
          <input v-model="displayName" type="text" autocomplete="name" maxlength="100" required data-testid="register-name" />
        </label>
        <label class="field">
          <span class="field__label">密碼</span>
          <input v-model="password" type="password" autocomplete="new-password" required data-testid="register-password" />
          <span class="field__hint" :class="{ 'auth-hint-warn': tooShort }">至少 {{ PASSWORD_MIN }} 個字元，可以用一句好記的話。</span>
        </label>
        <p v-if="error" class="auth-error" role="alert" data-testid="register-error">{{ error }}</p>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="register-submit">
          {{ busy ? "送出中…" : "註冊並寄送驗證信" }}
        </button>
      </form>
      <nav class="auth-links"><RouterLink to="/login">已經有帳號？登入</RouterLink></nav>
    </template>
  </section>
</template>
