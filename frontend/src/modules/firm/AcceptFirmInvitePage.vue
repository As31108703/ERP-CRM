<script setup lang="ts">
import { ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { accountPost, ApiError } from "../../api/client";
import { authErrorMessage } from "../../lib/authErrors";
import { clearLinkToken, peekLinkToken } from "../../lib/linkToken";
import { AUTH_API, useAuthStore } from "../../stores/auth";
import "../auth/auth.css";

/**
 * 加入記帳事務所：權杖來自信件連結 `/accept-firm-invite#token=`（只存在記憶體）。
 * 必須以收到邀請的 email 登入；還沒有帳號的人先註冊、驗證信箱、登入後再點連結。
 */
const auth = useAuthStore();
const router = useRouter();

const token = ref(peekLinkToken("accept-firm-invite"));
const busy = ref(false);
const error = ref("");
const mismatch = ref(false);
const loginTarget = { path: "/login", query: { redirect: "/accept-firm-invite" } };

async function accept(): Promise<void> {
  if (busy.value || !token.value) return;
  busy.value = true;
  error.value = "";
  try {
    const res = await accountPost<{ firm: { id: string } }>(AUTH_API.firmInviteAccept, { token: token.value });
    clearLinkToken("accept-firm-invite");
    await auth.me().catch(() => null);
    await router.replace(`/firm/${res.firm.id}`);
  } catch (err) {
    error.value = authErrorMessage(err);
    if (err instanceof ApiError && err.status === 410) {
      clearLinkToken("accept-firm-invite");
      token.value = null;
    }
    mismatch.value = err instanceof ApiError && err.status === 403;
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
  <section class="auth-card" data-testid="page-accept-firm-invite">
    <h1 class="auth-card__title">加入事務所</h1>

    <template v-if="!token">
      <p class="auth-error" role="alert">
        {{ error || "找不到邀請資訊。請直接點邀請信中的連結；如果已經點過，請向事務所負責人索取新的邀請。" }}
      </p>
      <nav class="auth-links">
        <RouterLink :to="auth.isAuthenticated ? '/' : '/login'">{{ auth.isAuthenticated ? "回到首頁" : "前往登入" }}</RouterLink>
      </nav>
    </template>

    <template v-else-if="auth.isAuthenticated">
      <p class="auth-card__lead">
        你目前以 <strong>{{ auth.account?.email }}</strong> 登入。按下「加入事務所」就會成為事務所的同仁。
      </p>
      <p v-if="error" class="auth-error" role="alert">{{ error }}</p>
      <div class="auth-links">
        <button type="button" class="btn btn--primary" :disabled="busy" data-testid="firm-invite-accept" @click="accept">
          {{ busy ? "加入中…" : "加入事務所" }}
        </button>
        <button v-if="mismatch" type="button" class="btn" @click="switchAccount">登出並改用其他帳號</button>
      </div>
    </template>

    <template v-else>
      <p class="auth-card__lead">你收到了一家記帳事務所的邀請。請用收到這封信的 email 登入；還沒有帳號的話，先註冊並完成 email 驗證，再回來點信中的連結。</p>
      <div class="auth-links">
        <RouterLink :to="loginTarget" class="btn btn--primary">登入</RouterLink>
        <RouterLink v-if="auth.canRegister" to="/register" class="btn">註冊新帳號</RouterLink>
      </div>
    </template>
  </section>
</template>
