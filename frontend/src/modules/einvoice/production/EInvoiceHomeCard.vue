<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvSummary } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { ATTENTION_PATH, fetchSummary, SETUP_PATH } from "./api";

/**
 * 首頁的電子發票卡片（`GET /einvoice/summary`）：還沒啟用（`status` 不是 `live`）時是「電子發票尚未開通」，
 * 有設定權限的連到設定精靈；啟用後是「發票異常 N 張」，連到「需要處理」。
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
    <template v-if="!live">
      <RouterLink v-if="canManage" :to="SETUP_PATH" class="ppage__name" data-testid="home-einvoice-setup">電子發票尚未開通</RouterLink>
      <span v-else class="ppage__name" data-testid="home-einvoice-setup">電子發票尚未開通</span>
      <p class="ppage__meta">{{ canManage ? "跟著設定精靈完成七個步驟就能開始開立。" : "請老闆到「電子發票設定」完成設定。" }}</p>
    </template>
    <template v-else>
      <RouterLink :to="ATTENTION_PATH" class="ppage__name" data-testid="home-einvoice-attention">{{ summary.attention_count ? `發票異常 ${summary.attention_count} 張` : "發票都正常" }}</RouterLink>
      <p v-if="summary.held_count" class="ppage__meta" data-testid="home-einvoice-held">有 {{ summary.held_count }} 張發票暫停中，還沒送出。</p>
    </template>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.home-einv {
  border-left: 3px solid var(--accent);
}
</style>
