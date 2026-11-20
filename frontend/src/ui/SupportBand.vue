<script setup lang="ts">
import { computed, ref } from "vue";
import { useRouter } from "vue-router";
import { formatDateTime } from "../lib/format";
import { SUPPORT_ROUTE } from "../lib/supportMode";
import { useAuthStore } from "../stores/auth";

/**
 * 支援模式的色帶：與正式環境的紅黃色帶不同色，說明「平台支援人員檢視中（唯讀，{到期時間}失效）」，
 * 並提供「結束檢視」。所有寫入按鈕由 writeGuard 停用。
 */
const auth = useAuthStore();
const router = useRouter();
const ending = ref(false);

const info = computed(() => auth.support);

async function end(): Promise<void> {
  ending.value = true;
  try {
    await auth.endSupport();
    await router.replace({ name: SUPPORT_ROUTE });
  } finally {
    ending.value = false;
  }
}
</script>

<template>
  <section v-if="info" class="sband" role="status" data-testid="support-band">
    <span class="sband__tag" aria-hidden="true">SUPPORT</span>
    <p class="sband__text">
      <strong data-testid="support-band-text">平台支援人員檢視中（唯讀，{{ formatDateTime(info.expires_at) }}失效）</strong>
      <span class="sband__who">{{ info.operator_name }}・{{ info.company_name }}・授權 #{{ info.grant_id }}</span>
    </p>
    <button type="button" class="btn btn--sm" :disabled="ending" data-testid="support-end" @click="end">結束檢視</button>
  </section>
</template>

<style scoped>
.sband {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-bottom: var(--gap);
  padding: 10px 14px;
  border: 1px solid var(--info);
  background: repeating-linear-gradient(-45deg, color-mix(in srgb, var(--info) 16%, transparent) 0 10px, transparent 10px 20px), var(--surface);
  overflow-wrap: anywhere;
}
.sband__tag {
  flex: none;
  font-size: 0.7rem;
  letter-spacing: 0.2em;
  color: var(--info);
}
.sband__text {
  flex: 1 1 240px;
  min-width: 0;
  margin: 0;
  display: grid;
  gap: 2px;
}
.sband__who {
  color: var(--ink-dim);
  font-size: 0.85rem;
}
</style>
