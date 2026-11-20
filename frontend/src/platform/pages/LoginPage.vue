<script setup lang="ts">
import { ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import "../../modules/auth/auth.css";
import { errorText, login } from "../platformApi";
import { homeRoute } from "../router";

/**
 * 平台管理後台登入：email、密碼與驗證器上的 6 位數字一次送出（兩步驟驗證必填，不收備用碼）。
 * 失敗時照登後端的訊息（不分是哪一項錯）。工作階段失效回到這裡時（`?expired=1`）先說明。
 */
const route = useRoute();
const router = useRouter();

const email = ref("");
const password = ref("");
const totp = ref("");
const busy = ref(false);
const error = ref("");
const expired = route.query.expired === "1";

async function submit(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  const code = totp.value.trim();
  if (!email.value.trim() || !password.value || !/^\d{6}$/.test(code)) {
    error.value = "請填寫 email、密碼與驗證器上的 6 位數字。";
    return;
  }
  busy.value = true;
  try {
    await login(email.value.trim(), password.value, code);
    password.value = "";
    totp.value = "";
    await router.replace(homeRoute());
  } catch (err) {
    error.value = errorText(err);
    totp.value = "";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-auth">
    <section class="auth-card" data-testid="platform-login">
      <h1 class="auth-card__title">登入平台管理</h1>
      <p class="auth-card__lead">營運人員專用，帳號與一般使用者的帳號分開。</p>
      <p v-if="expired" class="auth-ok" role="status" data-testid="platform-login-expired">登入已失效，請重新登入。</p>
      <form class="auth-form" novalidate @submit.prevent="submit">
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="email" type="email" autocomplete="username" required data-testid="platform-login-email" />
        </label>
        <label class="field">
          <span class="field__label">密碼</span>
          <input v-model="password" type="password" autocomplete="current-password" required data-testid="platform-login-password" />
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
            aria-describedby="platform-login-totp-hint"
            data-testid="platform-login-totp"
          />
          <span id="platform-login-totp-hint" class="field__hint">請輸入驗證器上的 6 位數字。</span>
        </label>
        <p v-if="error" class="auth-error" role="alert" data-testid="platform-login-error">{{ error }}</p>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="platform-login-submit">
          {{ busy ? "登入中…" : "登入" }}
        </button>
      </form>
    </section>
  </div>
</template>

<style scoped>
.pf-auth {
  display: flex;
  justify-content: center;
  padding-top: var(--pad);
}
</style>
