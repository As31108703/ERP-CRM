<script setup lang="ts">
import { ref } from "vue";
import { RouterLink } from "vue-router";
import { accountPost } from "../../api/client";
import { authErrorMessage } from "../../lib/authErrors";
import { AUTH_API } from "../../stores/auth";
import "./auth.css";

/** 忘記密碼：送出後一律顯示「已寄出」，不透露這個 email 是否有帳號（後端也一律回 202）。 */
const email = ref("");
const busy = ref(false);
const sent = ref(false);
const error = ref("");

async function submit(): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  try {
    await accountPost(AUTH_API.forgot, { email: email.value.trim() });
    sent.value = true;
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="auth-card" data-testid="page-forgot">
    <h1 class="auth-card__title">忘記密碼</h1>
    <template v-if="sent">
      <p class="auth-ok" role="status" data-testid="forgot-sent">
        如果這個 email 有帳號，我們已經寄出重設密碼的信。連結 1 小時內有效，請盡快到信箱查看。
      </p>
      <nav class="auth-links"><RouterLink to="/login">回到登入</RouterLink></nav>
    </template>
    <template v-else>
      <p class="auth-card__lead">輸入註冊時用的 email，我們會寄一封重設密碼的信給你。</p>
      <form class="auth-form" novalidate @submit.prevent="submit">
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="email" type="email" autocomplete="email" required data-testid="forgot-email" />
        </label>
        <p v-if="error" class="auth-error" role="alert">{{ error }}</p>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="forgot-submit">
          {{ busy ? "送出中…" : "寄送重設密碼信" }}
        </button>
      </form>
      <nav class="auth-links"><RouterLink to="/login">回到登入</RouterLink></nav>
    </template>
  </section>
</template>
