<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../api/client";
import type { CompanyModule } from "../../api/types";
import StatusSignal from "../../ui/StatusSignal.vue";
import { useWorkspaceStore } from "../../stores/workspace";
import { erpErrorMessage } from "../shared/production/errors";
import { COMPANY_API } from "./production";

/**
 * 啟用模組：建立公司之後再加功能。模組名稱、說明、狀態、不能啟用的原因、啟用前的說明與啟用後的
 * 下一步（例如期初餘額）都由後端給，照原文顯示；能不能啟用也由後端判斷（相依、方案、權限）。
 */
const store = useWorkspaceStore();
const items = ref<CompanyModule[]>([]);
const loadError = ref("");
const confirming = ref<string | null>(null);
const error = ref("");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    items.value = (await get<{ items: CompanyModule[] }>(COMPANY_API.modules)).items;
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}
onMounted(load);

function ask(key: string): void {
  error.value = "";
  confirming.value = key;
}

async function enable(key: string): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const res = await store.run("POST", COMPANY_API.enableModule, { module: key }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    await load();
    return;
  }
  confirming.value = null;
  await load();
}
</script>

<template>
  <section class="ppage__section" data-testid="company-modules">
    <h2 class="ppage__section-title">啟用模組</h2>
    <p class="ppage__lead">建立公司之後，也可以再啟用其他功能。已經啟用的模組不能關閉。</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <ul class="ppage__list">
      <li v-for="m in items" :key="m.key" class="ppage__row module" :data-testid="`module-${m.key}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ m.label }}</span>
          <span class="ppage__meta">{{ m.description }}</span>
          <span v-if="m.reason" class="ppage__meta" :data-testid="`module-reason-${m.key}`">{{ m.reason }}</span>
          <p v-if="confirming === m.key && m.notice" class="module__notice" :data-testid="`module-notice-${m.key}`">{{ m.notice }}</p>
          <p v-if="m.next" class="ppage__meta">
            <RouterLink :to="m.next.to" :data-testid="`module-next-${m.key}`">{{ m.next.label }}</RouterLink>
            <span class="module__explain">{{ m.next.explanation }}</span>
          </p>
        </div>
        <div class="ppage__actions">
          <StatusSignal :tone="m.enabled ? 'ok' : 'idle'" :label="m.status_label" />
          <template v-if="m.can_enable">
            <button v-if="confirming !== m.key" type="button" class="btn" :data-testid="`module-enable-${m.key}`" @click="ask(m.key)">啟用</button>
            <template v-else>
              <span v-if="m.confirm" class="module__confirm" :data-testid="`module-confirm-text-${m.key}`">{{ m.confirm }}</span>
              <button type="button" class="btn btn--primary" :disabled="store.busy" :data-testid="`module-confirm-${m.key}`" @click="enable(m.key)">確定啟用{{ m.label }}</button>
              <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="confirming = null">取消</button>
            </template>
          </template>
        </div>
      </li>
    </ul>
    <p v-if="error" class="ppage__error" role="alert" data-testid="module-error">{{ error }}</p>
  </section>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.module__notice {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-left: 3px solid var(--warn);
  background: var(--surface-2, transparent);
  font-size: 0.88rem;
  overflow-wrap: anywhere;
}
.module__confirm {
  font-size: 0.85rem;
  color: var(--warn);
  overflow-wrap: anywhere;
}
.module__explain {
  display: block;
  overflow-wrap: anywhere;
}
</style>
