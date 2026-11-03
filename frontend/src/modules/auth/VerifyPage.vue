<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { accountPost, ApiError } from "../../api/client";
import { authErrorMessage } from "../../lib/authErrors";
import { clearLinkToken, peekLinkToken } from "../../lib/linkToken";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import "./auth.css";

/** 驗證信箱：從信件連結取得權杖後自動送出，顯示結果。 */
const auth = useAuthStore();
const state = ref<"working" | "done" | "failed">("working");
const error = ref("");

/** 送出驗證；成功或連結失效（410）才清掉權杖，暫時性的錯誤（429、網路）可以再試。 */
const canRetry = ref(false);
async function submit(): Promise<void> {
  const token = peekLinkToken("verify");
  canRetry.value = false;
  if (!token) {
    state.value = "failed";
    error.value = "找不到驗證資訊。請直接點信中的連結，不要手動輸入網址。";
    return;
  }
  state.value = "working";
  try {
    await accountPost(AUTH_API.verify, { token });
    clearLinkToken("verify");
    state.value = "done";
  } catch (err) {
    state.value = "failed";
    error.value = authErrorMessage(err);
    if (err instanceof ApiError && err.status === 410) clearLinkToken("verify");
    else canRetry.value = true;
  }
}

onMounted(submit);
</script>

<template>
  <section class="auth-card" data-testid="page-verify">
    <h1 class="auth-card__title">驗證信箱</h1>
    <p v-if="state === 'working'" class="auth-card__lead" role="status">正在確認驗證連結…</p>
    <template v-else-if="state === 'done'">
      <p class="auth-ok" role="status" data-testid="verify-done">信箱驗證完成，現在可以登入了。</p>
      <nav class="auth-links"><RouterLink :to="auth.isAuthenticated ? '/' : '/login'">{{ auth.isAuthenticated ? "回到首頁" : "前往登入" }}</RouterLink></nav>
    </template>
    <template v-else>
      <p class="auth-error" role="alert" data-testid="verify-error">{{ error }}</p>
      <button v-if="canRetry" type="button" class="btn btn--primary" data-testid="verify-retry" @click="submit">再試一次</button>
      <p v-else class="auth-card__lead">驗證連結 48 小時內有效。過期的話，重新註冊一次就會收到新的驗證信。</p>
      <nav class="auth-links">
        <RouterLink to="/login">前往登入</RouterLink>
        <RouterLink v-if="auth.canRegister" to="/register">重新註冊</RouterLink>
      </nav>
    </template>
  </section>
</template>
