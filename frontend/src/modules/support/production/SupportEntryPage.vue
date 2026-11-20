<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { ApiError } from "../../../api/client";
import { erpErrorMessage } from "../../shared/production/errors";
import { clearSupportToken, peekSupportToken } from "../../../lib/supportMode";
import { SUPPORT_ENDED, useAuthStore } from "../../../stores/auth";
import "../../auth/auth.css";

/**
 * 平台支援人員的入口（`/#/support`）。平台後台「進入」產生的 `/?support_token=…` 由 main.ts 取出權杖並
 * 從網址移除後導到這裡；權杖不自動兌換，先請使用者確認（review M-7），而且這個瀏覽器已經以一般帳號
 * 登入、或登入狀態暫時無法確認時不兌換（以免把別人的瀏覽器變成支援身分）。確認後呼叫 `POST /api/v1/support/session/start`。
 * 沒有權杖時說明支援檢視已結束或連結無效。
 */
const auth = useAuthStore();
const router = useRouter();

const token = ref(peekSupportToken());
const working = ref(false);
const error = ref("");

/** 這個瀏覽器已經以一般帳號登入（`/auth/me` 有帳號）。 */
const signedIn = computed(() => auth.isAuthenticated);
/** 登入狀態暫時無法確認（`/auth/me` 5xx、429 或網路錯誤）：不知道是否已登入，先不兌換。 */
const unknown = computed(() => Boolean(auth.checkError));
const blocked = computed(() => signedIn.value || unknown.value);
const checking = ref(false);
async function recheck(): Promise<void> {
  checking.value = true;
  try {
    await auth.retryCheck();
  } finally {
    checking.value = false;
  }
}

async function enter(): Promise<void> {
  const value = token.value;
  if (!value || working.value || blocked.value) return;
  working.value = true;
  error.value = "";
  try {
    await auth.startSupport(value);
    clearSupportToken();
    token.value = null;
    await router.replace({ path: "/overview" });
  } catch (err) {
    error.value = erpErrorMessage(err);
    // 權杖只能用一次、60 秒內有效：失效（410）或已兌換就清掉，不能再按
    if (err instanceof ApiError && err.status >= 400 && err.status < 500 && err.status !== 429) {
      clearSupportToken();
      token.value = null;
    }
  } finally {
    working.value = false;
  }
}

function cancel(): void {
  clearSupportToken();
  token.value = null;
}
</script>

<template>
  <section class="auth-card" data-testid="page-support-entry">
    <h1 class="auth-card__title">平台支援人員檢視</h1>
    <template v-if="token">
      <p class="auth-card__lead">
        這個連結會讓目前的瀏覽器以平台支援人員身分，唯讀查看一家授權給我們的公司。每一次查看都會記在那家公司的操作紀錄。
      </p>
      <p class="auth-card__lead">只有平台營運人員本人從平台後台按下「進入」時才應該繼續；如果這個連結是別人傳給你的，請直接關閉這個分頁。</p>
      <p v-if="signedIn" class="auth-error" role="alert" data-testid="support-signed-in">
        這個瀏覽器已經以 {{ auth.account?.email }} 登入。請先登出，或改用無痕視窗從平台後台重新進入。
      </p>
      <template v-else-if="unknown">
        <p class="auth-error" role="alert" data-testid="support-check-failed">無法確認這個瀏覽器的登入狀態，請重新讀取後再進入</p>
        <button type="button" class="btn" :disabled="checking" data-testid="support-recheck" @click="recheck">重新讀取</button>
      </template>
      <p v-if="error" class="auth-error" role="alert" data-testid="support-entry-error">{{ error }}</p>
      <div class="support-actions">
        <button
          type="button"
          class="btn btn--primary"
          :disabled="working || blocked"
          data-testid="support-enter"
          @click="enter"
        >
          {{ working ? "處理中…" : "以平台支援人員身分進入" }}
        </button>
        <button type="button" class="btn btn--ghost" :disabled="working" data-testid="support-cancel" @click="cancel">取消</button>
      </div>
    </template>
    <template v-else>
      <p v-if="error" class="auth-error" role="alert" data-testid="support-entry-error">{{ error }}</p>
      <p v-else-if="auth.supportEnded" class="auth-error" role="alert" data-testid="support-ended">{{ SUPPORT_ENDED }}</p>
      <p v-else class="auth-card__lead" data-testid="support-none">目前沒有進行中的支援檢視。需要時請從平台後台重新進入。</p>
      <nav class="auth-links">
        <RouterLink v-if="auth.isSupport" to="/overview">回到檢視中的公司</RouterLink>
        <RouterLink v-else to="/login">前往登入</RouterLink>
      </nav>
    </template>
  </section>
</template>

<style scoped>
.support-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
