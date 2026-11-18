<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvSummary } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { ATTENTION_PATH, fetchSummary, SETUP_PATH } from "./api";

/**
 * 首頁的電子發票卡片（`GET /einvoice/summary`）：標題照登後端的 `headline`（例如「電子發票尚未開通」
 * 「電子發票暫停中」「發票異常 2 張」「沒有發票異常」），另列狀態（`status_label`）與本期（`current_period_label`）。
 * 啟用中（`live`）連到「需要處理」；其他狀態有設定權限的連到設定精靈。
 * 公司沒有啟用電子發票模組、或沒有 `einvoice:read` 時不顯示；讀不到也不顯示（首頁只是摘要）。
 */
const store = useWorkspaceStore();
const perms = computed(() => store.companyView?.permissions ?? []);
const enabled = computed(() => Boolean(store.companyView?.modules.includes("einvoice") && perms.value.includes("einvoice:read")));
const canManage = computed(() => perms.value.includes("einvoice:manage"));

const summary = ref<EinvSummary | null>(null);
onMounted(async () => {
  if (!enabled.value) return;
  try {
    summary.value = await fetchSummary();
  } catch {
    summary.value = null;
  }
});
const live = computed(() => summary.value?.status === "live");
</script>

<template>
  <section v-if="enabled && summary" class="ppage__section home-einv" data-testid="home-einvoice">
    <h2 class="ppage__section-title">電子發票</h2>
    <RouterLink v-if="live" :to="ATTENTION_PATH" class="ppage__name" data-testid="home-einvoice-headline">{{ summary.headline }}</RouterLink>
    <RouterLink v-else-if="canManage" :to="SETUP_PATH" class="ppage__name" data-testid="home-einvoice-headline">{{ summary.headline }}</RouterLink>
    <span v-else class="ppage__name" data-testid="home-einvoice-headline">{{ summary.headline }}</span>
    <p class="ppage__meta" data-testid="home-einvoice-meta">{{ summary.status_label }}・本期 {{ summary.current_period_label }}</p>
    <p v-if="!live" class="ppage__meta">{{ canManage ? "到「電子發票設定」跟著步驟完成設定。" : "請老闆到「電子發票設定」完成設定。" }}</p>
    <p v-if="summary.held_count" class="ppage__meta" data-testid="home-einvoice-held">有 {{ summary.held_count }} 張發票還沒送出。</p>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.home-einv {
  border-left: 3px solid var(--accent);
}
</style>
