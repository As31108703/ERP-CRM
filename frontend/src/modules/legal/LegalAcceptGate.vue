<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ApiError } from "../../api/client";
import type { PendingLegal } from "../../api/types";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import { LEGAL_ROUTE, requiredDocuments } from "./legal";

/**
 * 重新同意條款（雲端正式模式的 `pending_legal`）：主畫面之前先顯示每份文件的差異摘要（後端給）與
 * 「同意」。沒有同意照樣可以查詢與匯出（後端不鎖資料）：按「先去匯出資料」先略過，這個分頁改在
 * 上方顯示一行提示，隨時可以回來同意。個資委託處理條款由老闆代表各自的公司同意。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const busy = ref<string | null>(null);
const error = ref("");
const heading = ref<HTMLElement | null>(null);

const items = computed(() => auth.pendingLegal);
const names = computed(() => [...new Set(items.value.map((d) => `「${d.label}」`))].join("、"));

function itemKey(d: PendingLegal): string {
  return `${d.kind}:${d.version}:${d.company_id ?? ""}`;
}

function href(kind: string): string {
  return router.resolve({ name: LEGAL_ROUTE, params: { kind } }).href;
}

async function focusHeading(): Promise<void> {
  await nextTick();
  heading.value?.focus();
}
onMounted(() => {
  if (auth.legalBlocking) void focusHeading();
});
watch(
  () => auth.legalBlocking,
  (on) => {
    if (on) void focusHeading();
  },
);

async function accept(d: PendingLegal): Promise<void> {
  if (busy.value) return;
  busy.value = itemKey(d);
  error.value = "";
  try {
    await auth.acceptLegal(d);
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : "同意沒有送出，請再試一次。";
    // 版本剛換新：重新讀取待同意的清單（顯示新版本的摘要）
    if (requiredDocuments(err)) await auth.me().catch(() => null);
  } finally {
    busy.value = null;
  }
}

/** 先不同意：這個分頁可以照常查詢；有匯出權限時直接前往完整資料匯出包。 */
async function exportFirst(): Promise<void> {
  error.value = "";
  auth.deferLegal(true);
  if ((store.companyView?.permissions ?? []).includes("company:export")) await router.push({ name: "company-export" });
}
</script>

<template>
  <section v-if="auth.legalBlocking" class="lgate" aria-labelledby="lgate-title" data-testid="legal-gate">
    <h1 id="lgate-title" ref="heading" class="lgate__title" tabindex="-1">條款有更新，請先看過再繼續</h1>
    <p class="lgate__lead">以下文件有新版本。請看過改了什麼，同意後就能繼續使用；需要的話也可以先匯出資料。</p>
    <p v-if="error" class="lgate__error" role="alert" data-testid="legal-gate-error">{{ error }}</p>
    <ul class="lgate__list">
      <li v-for="d in items" :key="itemKey(d)" class="lgate__item" :data-testid="`legal-gate-item-${d.kind}`">
        <h2 class="lgate__name">
          {{ d.label }}
          <span class="lgate__ver">第 {{ d.version }} 版，{{ formatDateTime(d.effective_at) }} 起生效</span>
        </h2>
        <p v-if="d.company_name" class="lgate__company" data-testid="legal-gate-company">代表「{{ d.company_name }}」同意</p>
        <p v-if="d.summary" class="lgate__summary" data-testid="legal-gate-summary">{{ d.summary }}</p>
        <p v-else class="lgate__summary lgate__summary--none">你還沒有同意過這份文件，請閱讀全文。</p>
        <div class="lgate__actions">
          <a :href="href(d.kind)" target="_blank" rel="noopener" class="btn btn--ghost btn--sm" :data-testid="`legal-gate-read-${d.kind}`">閱讀全文</a>
          <button
            type="button"
            class="btn btn--primary btn--sm"
            :disabled="busy !== null"
            :aria-label="d.company_name ? `代表「${d.company_name}」同意${d.label}` : `同意${d.label}`"
            :data-testid="`legal-gate-accept-${d.kind}`"
            @click="accept(d)"
          >
            {{ busy === itemKey(d) ? "送出中…" : "同意" }}
          </button>
        </div>
      </li>
    </ul>
    <div class="lgate__skip">
      <p class="lgate__lead">還沒同意之前，你照樣可以登入、查詢與匯出資料。</p>
      <button type="button" class="btn btn--sm" :disabled="busy !== null" data-testid="legal-gate-export" @click="exportFirst">先去匯出資料</button>
    </div>
  </section>
  <section v-else-if="auth.isProduction && auth.pendingLegal.length" class="lgate-band" role="status" data-testid="legal-gate-band">
    <p class="lgate-band__msg">還有{{ names }}等你同意，目前可以查詢與匯出資料。</p>
    <button type="button" class="btn btn--sm" data-testid="legal-gate-resume" @click="auth.deferLegal(false)">檢視並同意</button>
  </section>
</template>

<style scoped>
.lgate {
  display: grid;
  gap: 14px;
  max-width: 760px;
  padding: calc(var(--pad) * 1.25);
  background: var(--surface);
  border: 1px solid var(--line-strong);
  border-left: 3px solid var(--accent);
  overflow-wrap: anywhere;
}
.lgate__title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 1.2rem;
  outline: none;
}
.lgate__lead {
  margin: 0;
  color: var(--ink-dim);
}
.lgate__error {
  margin: 0;
  padding: 8px 12px;
  border-left: 3px solid var(--danger);
  background: color-mix(in srgb, var(--danger) 8%, transparent);
}
.lgate__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 12px;
}
.lgate__item {
  display: grid;
  gap: 8px;
  padding: 12px 14px;
  border: 1px solid var(--line);
}
.lgate__name {
  margin: 0;
  font-size: 1rem;
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  align-items: baseline;
}
.lgate__ver {
  font-size: 0.85rem;
  font-weight: normal;
  color: var(--ink-dim);
}
.lgate__company {
  margin: 0;
  font-weight: 600;
}
.lgate__summary {
  margin: 0;
  white-space: pre-line;
  line-height: 1.7;
}
.lgate__summary--none {
  color: var(--ink-dim);
}
.lgate__actions,
.lgate__skip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  align-items: center;
}
.lgate-band {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  align-items: center;
  margin-bottom: var(--gap);
  padding: 8px 12px;
  border-left: 3px solid var(--accent);
  background: color-mix(in srgb, var(--accent) 8%, transparent);
  overflow-wrap: anywhere;
}
.lgate-band__msg {
  margin: 0;
  flex: 1 1 16em;
}
</style>
