<script setup lang="ts">
import { nextTick, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../api/client";
import type { CompanyModule } from "../../api/types";
import { useWriteGuard } from "../../lib/writeGuard";
import StatusSignal from "../../ui/StatusSignal.vue";
import { useWorkspaceStore } from "../../stores/workspace";
import { erpErrorMessage } from "../shared/production/errors";
import { COMPANY_API } from "./production";

/**
 * 啟用模組：建立公司之後再加功能。模組名稱、說明、狀態、不能啟用的原因、啟用前的說明與啟用後的
 * 下一步（例如期初餘額）都由後端給，照原文顯示；能不能啟用也由後端判斷（相依、方案、權限）。
 */
const store = useWorkspaceStore();
// 唯讀或支援模式時停用「啟用／確定啟用」，滑過時說明原因（與同頁的 FormDialog 一致）
const guard = useWriteGuard();
const root = ref<HTMLElement | null>(null);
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

/** 把焦點移到某個模組列裡的按鈕（`data-module-focus` 標記）；按鈕以 v-if 換掉時焦點不會掉到頁面最上面。 */
async function focusIn(key: string, which: "enable" | "confirm" | "next"): Promise<void> {
  await nextTick();
  root.value?.querySelector<HTMLElement>(`[data-module-row="${key}"] [data-module-focus="${which}"]`)?.focus();
}

function ask(key: string): void {
  if (guard.disabled.value) return;
  error.value = "";
  confirming.value = key;
  void focusIn(key, "confirm");
}

/** 「確定啟用」帶上啟用前的說明與「不能關閉」（報讀器在按鈕上就聽得到）。 */
function describedBy(m: CompanyModule): string | undefined {
  const ids = [m.notice ? `module-notice-${m.key}` : "", m.confirm ? `module-confirm-text-${m.key}` : ""].filter(Boolean);
  return ids.length ? ids.join(" ") : undefined;
}

function cancel(key: string): void {
  confirming.value = null;
  void focusIn(key, "enable");
}

async function enable(key: string): Promise<void> {
  if (store.busy || guard.disabled.value) return;
  error.value = "";
  const res = await store.run("POST", COMPANY_API.enableModule, { module: key }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    await load();
    return;
  }
  confirming.value = null;
  await load();
  // 啟用後按鈕消失：焦點移到下一步的連結（有的話）
  void focusIn(key, "next");
}
</script>

<template>
  <section ref="root" class="ppage__section" data-testid="company-modules">
    <h2 class="ppage__section-title">啟用模組</h2>
    <p class="ppage__lead">建立公司之後，也可以再啟用其他功能。已經啟用的模組不能關閉。</p>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <ul class="ppage__list">
      <li v-for="m in items" :key="m.key" class="ppage__row module" :data-module-row="m.key" :data-testid="`module-${m.key}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ m.label }}</span>
          <span class="ppage__meta">{{ m.description }}</span>
          <span v-if="m.reason" class="ppage__meta" :data-testid="`module-reason-${m.key}`">{{ m.reason }}</span>
          <p v-if="confirming === m.key && m.notice" :id="`module-notice-${m.key}`" class="module__notice" :data-testid="`module-notice-${m.key}`">{{ m.notice }}</p>
          <p v-if="m.next" class="ppage__meta">
            <RouterLink :to="m.next.to" data-module-focus="next" :data-testid="`module-next-${m.key}`">{{ m.next.label }}</RouterLink>
            <span class="module__explain">{{ m.next.explanation }}</span>
          </p>
        </div>
        <div class="ppage__actions">
          <StatusSignal :tone="m.enabled ? 'ok' : 'idle'" :label="m.status_label" />
          <template v-if="m.can_enable">
            <button
              v-if="confirming !== m.key"
              type="button"
              class="btn"
              :disabled="guard.disabled.value"
              :title="guard.reason.value ?? undefined"
              data-module-focus="enable"
              :data-testid="`module-enable-${m.key}`"
              @click="ask(m.key)"
            >
              啟用
            </button>
            <template v-else>
              <span v-if="m.confirm" :id="`module-confirm-text-${m.key}`" class="module__confirm" :data-testid="`module-confirm-text-${m.key}`">{{ m.confirm }}</span>
              <button
                type="button"
                class="btn btn--primary"
                :disabled="store.busy || guard.disabled.value"
                :title="guard.reason.value ?? undefined"
                :aria-describedby="describedBy(m)"
                data-module-focus="confirm"
                :data-testid="`module-confirm-${m.key}`"
                @click="enable(m.key)"
              >
                確定啟用{{ m.label }}
              </button>
              <button type="button" class="btn btn--ghost" :disabled="store.busy" :data-testid="`module-cancel-${m.key}`" @click="cancel(m.key)">取消</button>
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
