<script setup lang="ts">
import { computed, reactive, ref, shallowRef, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, ReviewGroup, ReviewOut, ReviewVoucher } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { asApiError } from "./components/accountingApi";
import { actionOf, BK_API, fetchReview } from "./components/bookkeeperApi";
import { thisMonth, toMonthInput, toPeriod } from "./components/ledgerApi";
import PlainError from "./components/PlainError.vue";
import { yuan } from "./components/voucherApi";

/**
 * 傳票確認（`/erp/accounting/review?period=YYYYMM`，記帳士用）：後端依來源分組（出貨、進貨、門市…），
 * 有警示的傳票集中在最上面並列出原因；每組沒有警示的傳票可以「整批確認」（送該組的 `clean_ids`）。
 * 每張傳票的按鈕只照後端的 `actions`：帶 `to` 的（例如「調整」連到傳票頁）是連結，`question` 是「詢問客戶」。
 * 760px 以下每張傳票是一張卡片，整批確認的按鈕固定在畫面底部。
 */
const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();

const period = computed(() => (typeof route.query.period === "string" && /^\d{6}$/.test(route.query.period) ? route.query.period : thisMonth()));
const data = shallowRef<ReviewOut | null>(null);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
let seq = 0;

async function load(): Promise<void> {
  const mine = ++seq;
  loadError.value = null;
  try {
    const res = await fetchReview(period.value);
    if (mine === seq) data.value = res;
  } catch (err) {
    if (mine === seq) {
      data.value = null;
      loadError.value = asApiError(err, "讀不到要確認的傳票，請稍後再試。");
    }
  }
}

function choosePeriod(e: Event): void {
  const v = toPeriod((e.target as HTMLInputElement).value);
  if (/^\d{6}$/.test(v)) void router.replace({ query: { ...route.query, period: v } });
}

const reviewAction = computed(() => actionOf(data.value?.actions, "review"));
/** 有警示的傳票（所有組的）集中在最上面。 */
const warned = computed(() => (data.value?.groups ?? []).flatMap((g) => g.warnings.map((w) => ({ group: g, v: w }))));
const cleanGroups = computed(() => (data.value?.groups ?? []).filter((g) => g.clean_ids.length || g.items.length));
const voucherPath = (id: string) => `/erp/accounting/vouchers/${encodeURIComponent(id)}`;
/** 每張傳票的按鈕：帶 `to` 的是連結，`question` 打開詢問；其他動詞不顯示。 */
const voucherActions = (v: ReviewVoucher): AccAction[] => (v.actions ?? []).filter((a) => a.to || a.verb === "question");

/* ── 確認 ─────────────────────────── */
async function confirm(ids: string[], done: string): Promise<void> {
  if (!reviewAction.value || !ids.length || store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("POST", BK_API.reviewConfirm, { voucher_ids: ids }, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有確認成功，請再試一次。");
    return;
  }
  notice.value = done;
  await load();
}
const confirmGroup = (g: ReviewGroup) => confirm([...g.clean_ids], `${g.label}：已確認 ${g.clean_ids.length} 張。`);

/* ── 詢問客戶 ─────────────────────────── */
const asking = reactive<{ id: string; text: string }>({ id: "", text: "" });
const askError = ref<ApiError | null>(null);
function openAsk(v: ReviewVoucher): void {
  asking.id = v.voucher_id;
  asking.text = "";
  askError.value = null;
}
async function ask(): Promise<void> {
  if (store.busy) return;
  askError.value = null;
  const text = asking.text.trim();
  if (!text) {
    askError.value = asApiError(null, "請寫下要問客戶什麼。");
    return;
  }
  const res = await store.run("POST", BK_API.questions, { voucher_id: asking.id, text }, { localError: true });
  if (res === null) {
    askError.value = asApiError(store.lastError, store.error || "沒有送出，請再試一次。");
    return;
  }
  asking.id = "";
  notice.value = "已經詢問客戶，對方回覆後會回到這裡。";
  await load();
}

watch(
  period,
  () => {
    asking.id = "";
    notice.value = "";
    error.value = null;
    void load();
  },
  { immediate: true },
);
</script>

<template>
  <div class="ppage" data-testid="page-review">
    <PageHead code="REVIEW" title="傳票確認" lead="系統先把有警示的傳票排在最上面並說明原因；其他沒問題的可以一組一組整批確認。" />
    <label class="field review-period">
      <span class="field__label">月份</span>
      <input type="month" :value="toMonthInput(period)" data-testid="review-period" @change="choosePeriod" />
    </label>
    <PlainError :error="loadError" testid="review-load-error" />
    <p v-if="notice" class="ppage__ok" role="status" data-testid="review-ok">{{ notice }}</p>
    <PlainError :error="error" testid="review-error" />

    <template v-if="data">
      <p v-if="!warned.length && !cleanGroups.length" class="ppage__empty" data-testid="review-empty">{{ data.period_label }}沒有要確認的傳票。</p>

      <section v-if="warned.length" class="ppage__section review-warned" data-testid="review-warnings">
        <h2 class="ppage__section-title">先看這幾張（{{ warned.length }}）</h2>
        <ul class="review-cards">
          <li v-for="{ group, v } in warned" :key="v.voucher_id" class="review-card" :data-testid="`review-warning-${v.voucher_id}`">
            <div class="review-card__main">
              <RouterLink :to="voucherPath(v.voucher_id)" class="ppage__name">{{ v.doc_no || "草稿" }}</RouterLink>
              <span class="ppage__meta">{{ group.label }}<template v-if="v.voucher_date"> · {{ v.voucher_date }}</template><template v-if="typeof v.amount === 'number'"> · <span class="num">{{ yuan(v.amount) }}</span> 元</template></span>
              <span>{{ v.summary }}</span>
              <ul class="review-reasons" data-testid="review-reasons">
                <li v-for="r in v.reasons ?? []" :key="r.code">{{ r.label }}</li>
              </ul>
            </div>
            <div class="ppage__actions">
              <template v-for="a in voucherActions(v)" :key="a.verb">
                <RouterLink v-if="a.to" :to="a.to" class="btn btn--sm" :data-testid="`review-action-${a.verb}-${v.voucher_id}`">{{ a.label }}</RouterLink>
                <button v-else type="button" class="btn btn--sm" :data-testid="`review-action-${a.verb}-${v.voucher_id}`" @click="openAsk(v)">{{ a.label }}</button>
              </template>
              <button v-if="reviewAction" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`review-one-${v.voucher_id}`" @click="confirm([v.voucher_id], `${v.doc_no || '這張傳票'}：已確認。`)">確認這張</button>
            </div>
            <form v-if="asking.id === v.voucher_id" class="review-ask" novalidate data-testid="review-ask" @submit.prevent="ask">
              <label class="field">
                <span class="field__label">要問客戶什麼？</span>
                <textarea v-model="asking.text" rows="2" maxlength="500" data-testid="review-ask-text" />
              </label>
              <PlainError :error="askError" testid="review-ask-error" />
              <div class="ppage__actions">
                <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="review-ask-submit">送出</button>
                <button type="button" class="btn btn--ghost btn--sm" @click="asking.id = ''">取消</button>
              </div>
            </form>
          </li>
        </ul>
      </section>

      <section v-for="g in cleanGroups" :key="g.source_group" class="ppage__section review-group" :data-testid="`review-group-${g.source_group}`">
        <h2 class="ppage__section-title">{{ g.label }}（{{ g.clean_ids.length }}）</h2>
        <ul class="review-cards">
          <li v-for="v in g.items" :key="v.voucher_id" class="review-card" :data-testid="`review-item-${v.voucher_id}`">
            <div class="review-card__main">
              <RouterLink :to="voucherPath(v.voucher_id)" class="ppage__name">{{ v.doc_no || "草稿" }}</RouterLink>
              <span class="ppage__meta"><template v-if="v.voucher_date">{{ v.voucher_date }}</template><template v-if="typeof v.amount === 'number'"> · <span class="num">{{ yuan(v.amount) }}</span> 元</template></span>
              <span>{{ v.summary }}</span>
            </div>
            <div class="ppage__actions">
              <template v-for="a in voucherActions(v)" :key="a.verb">
                <RouterLink v-if="a.to" :to="a.to" class="btn btn--sm btn--ghost" :data-testid="`review-action-${a.verb}-${v.voucher_id}`">{{ a.label }}</RouterLink>
                <button v-else type="button" class="btn btn--sm btn--ghost" :data-testid="`review-action-${a.verb}-${v.voucher_id}`" @click="openAsk(v)">{{ a.label }}</button>
              </template>
            </div>
            <form v-if="asking.id === v.voucher_id" class="review-ask" novalidate data-testid="review-ask" @submit.prevent="ask">
              <label class="field">
                <span class="field__label">要問客戶什麼？</span>
                <textarea v-model="asking.text" rows="2" maxlength="500" data-testid="review-ask-text" />
              </label>
              <PlainError :error="askError" testid="review-ask-error" />
              <div class="ppage__actions">
                <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="review-ask-submit">送出</button>
                <button type="button" class="btn btn--ghost btn--sm" @click="asking.id = ''">取消</button>
              </div>
            </form>
          </li>
        </ul>
        <div v-if="reviewAction && g.clean_ids.length" class="review-bulk">
          <button type="button" class="btn btn--primary" :disabled="store.busy" :data-testid="`review-bulk-${g.source_group}`" @click="confirmGroup(g)">
            {{ reviewAction.label }}（{{ g.clean_ids.length }} 張）
          </button>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.review-period {
  max-width: 220px;
}
.review-warned {
  border-left: 3px solid var(--warn);
}
.review-cards {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
}
.review-card {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 16px;
  padding: 10px 2px;
  border-bottom: 1px solid var(--line);
}
.review-card:last-child {
  border-bottom: 0;
}
.review-card__main {
  display: grid;
  gap: 2px;
  min-width: 0;
  overflow-wrap: anywhere;
}
.review-reasons {
  margin: 2px 0 0;
  padding-left: 1.2em;
  color: var(--warn);
}
.review-ask {
  flex-basis: 100%;
  display: grid;
  gap: 8px;
  max-width: 640px;
}
.review-bulk {
  display: flex;
  justify-content: flex-end;
}
@media (max-width: 760px) {
  .review-cards {
    gap: 10px;
  }
  .review-card {
    display: grid;
    padding: 12px;
    border: 1px solid var(--line);
    border-radius: var(--radius-sm);
    background: var(--surface);
  }
  .review-card:last-child {
    border-bottom: 1px solid var(--line);
  }
  .review-bulk {
    position: sticky;
    bottom: 0;
    z-index: 2;
    padding: 8px 0;
    background: var(--bg, var(--surface));
    border-top: 1px solid var(--line);
  }
  .review-bulk .btn {
    flex: 1;
  }
}
</style>
