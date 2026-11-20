<script setup lang="ts">
import { ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { ApiError, get } from "../../api/client";
import type { LegalDocument } from "../../api/types";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import MarkdownText from "../../ui/MarkdownText.vue";
import { LEGAL_API } from "./legal";
import "../auth/auth.css";

/**
 * 條款的公開頁（`/#/legal/{kind}`，登入與否都能看；preflight R-29）：目前生效的版本、生效時間與內容。
 * 文件名稱與錯誤訊息照登後端（沒有這份文件時 404 `legal_missing`）。
 */
const route = useRoute();
const auth = useAuthStore();
const doc = ref<LegalDocument | null>(null);
const error = ref("");
const loading = ref(false);

async function load(kind: string): Promise<void> {
  loading.value = true;
  error.value = "";
  doc.value = null;
  try {
    doc.value = await get<LegalDocument>(LEGAL_API.document(kind));
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : "讀不到這份文件，請重新整理頁面。";
  } finally {
    loading.value = false;
  }
}

watch(
  () => String(route.params.kind ?? ""),
  (kind) => void load(kind),
  { immediate: true },
);
</script>

<template>
  <article class="auth-card legal-page" data-testid="page-legal" :aria-busy="loading">
    <template v-if="doc">
      <h1 class="auth-card__title" data-testid="legal-title">{{ doc.label }}</h1>
      <p class="auth-card__lead" data-testid="legal-meta">第 {{ doc.version }} 版，{{ formatDateTime(doc.effective_at) }} 起生效</p>
      <MarkdownText :source="doc.content_md" data-testid="legal-content" />
    </template>
    <p v-else-if="error" class="auth-error" role="alert" data-testid="legal-error">{{ error }}</p>
    <p v-else class="auth-card__lead">讀取中…</p>
    <nav class="auth-links">
      <RouterLink :to="auth.isAuthenticated ? '/' : '/login'">{{ auth.isAuthenticated ? "回到首頁" : "回到登入" }}</RouterLink>
    </nav>
  </article>
</template>

<style scoped>
.legal-page {
  width: min(760px, 100%);
}
</style>
