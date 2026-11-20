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
 * 「同意」。沒有同意照樣可以查詢與匯出（後端不鎖資料）：有匯出權限時可以按「先去匯出資料」先略過，
 * 這個分頁改在上方顯示一行提示，隨時可以回來同意；沒有匯出權限時只能閱讀全文、同意或登出。
 * 個資委託處理條款由老闆代表各自的公司同意。同意一份之後焦點移到下一份的「同意」，全部同意後移到主內容。
 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const router = useRouter();

const busy = ref<string | null>(null);
const error = ref("");
const heading = ref<HTMLElement | null>(null);

const items = computed(() => auth.pendingLegal);
/** 目前公司有完整資料匯出包的權限（`company:export`）；沒有公司或沒有權限時不提供略過。 */
const canExport = computed(() => (store.companyView?.permissions ?? []).includes("company:export"));
const root = ref<HTMLElement | null>(null);
const leaving = ref(false);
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
    busy.value = null;
    await nextTick();
    // 還有其他文件：移到下一份的「同意」（按鈕恢復可按之後）；全部同意後畫面換回主內容，焦點移到主內容
    const next = root.value?.querySelector<HTMLButtonElement>("[data-legal-accept]");
    if (next) next.focus();
    else document.getElementById("main")?.focus();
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
  if (!canExport.value) return;
  auth.deferLegal(true);
  await router.push({ name: "company-export" });
}

/** 不同意也不匯出：登出這個瀏覽器。 */
async function signOut(): Promise<void> {
  if (leaving.value) return;
  leaving.value = true;
  try {
    await auth.logout();
    store.reset();
    await router.replace("/login");
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : "登出失敗，請再試一次。";
  } finally {
    leaving.value = false;
  }
}
</script>

<template>
  <section v-if="auth.legalBlocking" ref="root" class="lgate" aria-labelledby="lgate-title" data-testid="legal-gate">
    <h1 id="lgate-title" ref="heading" class="lgate__title" tabindex="-1">條款有更新，請先看過再繼續</h1>
    <p class="lgate__lead" data-testid="legal-gate-lead">
      以下文件有新版本。請看過改了什麼，同意後就能繼續使用{{ canExport ? "；需要的話也可以先匯出資料" : "" }}。
    </p>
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
            data-legal-accept
            @click="accept(d)"
          >
            {{ busy === itemKey(d) ? "送出中…" : "同意" }}
          </button>
        </div>
      </li>
    </ul>
    <div class="lgate__skip">
      <template v-if="canExport">
        <p class="lgate__lead">還沒同意之前，你照樣可以查詢與匯出資料。</p>
        <button type="button" class="btn btn--sm" :disabled="busy !== null" data-testid="legal-gate-export" @click="exportFirst">先去匯出資料</button>
      </template>
      <p v-else class="lgate__lead">還不想同意的話，可以先閱讀全文，或登出。</p>
      <button type="button" class="btn btn--sm btn--ghost" :disabled="busy !== null || leaving" data-testid="legal-gate-logout" @click="signOut">登出</button>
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
