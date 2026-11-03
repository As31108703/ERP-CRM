<script setup lang="ts">
import { onBeforeUnmount, ref } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { ApiError } from "../../api/client";
import { authErrorMessage, waitSeconds } from "../../lib/authErrors";
import { safeRedirect } from "../../lib/redirect";
import { useAuthStore } from "../../stores/auth";
import "./auth.css";

/**
 * 登入：email 與密碼；帳號開啟兩步驟驗證時（後端回 totp_required）再出現驗證碼欄位。
 * 嘗試太多次（login_throttled）時顯示倒數秒數，倒數結束前不能再送出。
 */
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();

const email = ref("");
const password = ref("");
const totp = ref("");
const needTotp = ref(false);
const busy = ref(false);
const error = ref("");
const waitLeft = ref(0);
const waitText = ref("");
let timer: ReturnType<typeof setInterval> | null = null;

function stopTimer(): void {
  if (timer !== null) clearInterval(timer);
  timer = null;
}
onBeforeUnmount(stopTimer);

function startWait(seconds: number): void {
  stopTimer();
  waitLeft.value = seconds;
  timer = setInterval(() => {
    waitLeft.value = Math.max(0, waitLeft.value - 1);
    if (waitLeft.value === 0) {
      stopTimer();
      error.value = "";
    }
  }, 1000);
}

async function submit(): Promise<void> {
  if (busy.value || waitLeft.value > 0) return;
  busy.value = true;
  error.value = "";
  try {
    await auth.login({ email: email.value.trim(), password: password.value, totp: needTotp.value ? totp.value.trim() : undefined });
    password.value = "";
    totp.value = "";
    await router.replace(safeRedirect(route.query.redirect) ?? "/");
  } catch (err) {
    if (err instanceof ApiError && err.code === "totp_required") {
      needTotp.value = true;
      error.value = "";
    } else {
      error.value = authErrorMessage(err, "login");
      const seconds = err instanceof ApiError && err.status === 429 ? waitSeconds(err) : null;
      if (seconds) {
        waitText.value = err instanceof ApiError && err.code === "login_throttled" ? "嘗試次數太多" : "操作太頻繁";
        startWait(seconds);
      }
      if (err instanceof ApiError && err.code === "totp_invalid") totp.value = "";
    }
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="auth-card" data-testid="page-login">
    <h1 class="auth-card__title">登入</h1>
    <p v-if="auth.sessionExpired" class="auth-ok" role="status" data-testid="login-expired">登入已失效，請重新登入。</p>
    <form class="auth-form" novalidate @submit.prevent="submit">
      <label class="field">
        <span class="field__label">Email</span>
        <input v-model="email" type="email" autocomplete="username" required data-testid="login-email" />
      </label>
      <label class="field">
        <span class="field__label">密碼</span>
        <input v-model="password" type="password" autocomplete="current-password" required data-testid="login-password" />
      </label>
      <label v-if="needTotp" class="field">
        <span class="field__label">兩步驟驗證碼</span>
        <input
          v-model="totp"
          type="text"
          inputmode="numeric"
          autocomplete="one-time-code"
          required
          data-testid="login-totp"
        />
        <span class="field__hint">請輸入驗證器上的 6 位數字；手機不在身邊時，可以輸入一組備用碼。</span>
      </label>
      <p v-if="error" class="auth-error" role="alert" data-testid="login-error">
        <template v-if="waitLeft > 0">{{ waitText }}，請等 {{ waitLeft }} 秒後再試。</template>
        <template v-else>{{ error }}</template>
      </p>
      <button type="submit" class="btn btn--primary" :disabled="busy || waitLeft > 0" data-testid="login-submit">
        {{ busy ? "登入中…" : "登入" }}
      </button>
    </form>
    <nav class="auth-links" aria-label="其他選項">
      <RouterLink to="/forgot-password">忘記密碼？</RouterLink>
      <RouterLink v-if="auth.canRegister" to="/register" data-testid="register-link">還沒有帳號？註冊</RouterLink>
    </nav>
  </section>
</template>
