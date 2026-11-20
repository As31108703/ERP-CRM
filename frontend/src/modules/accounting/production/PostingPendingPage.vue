<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { RouterLink, useRouter } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { AccAction, PostingPendingItem } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { docPath } from "../../shared/production/routes";
import { asApiError } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import { fetchPending, type PostingPendingNotice, VOUCHER_API } from "./components/voucherApi";

/**
 * 入帳待處理：單據過帳後沒能自動產生傳票的事件（月份已結帳、少了科目、資料不完整…）。
 * 每列顯示後端的白話原因與它給的處理按鈕；有網址的按鈕是連結，其他送出對應的命令。
 */
const router = useRouter();
const store = useWorkspaceStore();

const items = shallowRef<PostingPendingItem[]>([]);
const notices = shallowRef<PostingPendingNotice[]>([]);
const noticeError = ref<ApiError | null>(null);
const loading = ref(false);
const loadError = ref<ApiError | null>(null);
const rowError = ref<{ eventId: number; error: ApiError } | null>(null);
const notice = ref("");

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = null;
  try {
    const res = await fetchPending();
    items.value = res.items ?? [];
    notices.value = res.notices ?? [];
  } catch (err) {
    loadError.value = asApiError(err, "讀不到入帳待處理清單，請稍後再試。");
  } finally {
    loading.value = false;
  }
}
onMounted(() => void load());

/** 動作代碼 → 要送的命令。顯示文字一律用後端的 `label`。 */
function request(it: PostingPendingItem, verb: string): { path: string; body: Record<string, unknown> } | null {
  if (verb === "retry") return { path: VOUCHER_API.retry, body: { event_id: it.event_id, post_to: "original" } };
  if (verb === "first_open") return { path: VOUCHER_API.retry, body: { event_id: it.event_id, post_to: "first_open" } };
  if (verb === "complete_manually") return { path: VOUCHER_API.completeManually, body: { event_id: it.event_id } };
  return null;
}

/** 清單之外的問題的動作（目前只有「重新補傳票」）；顯示文字用後端的 `label`。 */
async function runNotice(a: AccAction): Promise<void> {
  if (a.verb !== "backfill_retry" || store.busy) return;
  noticeError.value = null;
  notice.value = "";
  const res = await store.run("POST", VOUCHER_API.backfillRetry, {}, { localError: true });
  if (res === null) {
    noticeError.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
    return;
  }
  notice.value = `已完成「${a.label}」。`;
  await load();
}

function visible(it: PostingPendingItem): AccAction[] {
  return (it.actions ?? []).filter((a) => a.to || request(it, a.verb) !== null);
}

async function run(it: PostingPendingItem, a: AccAction): Promise<void> {
  const req = request(it, a.verb);
  if (!req || store.busy) return;
  rowError.value = null;
  notice.value = "";
  const res = await store.run<{ result: string | null }>("POST", req.path, req.body, { localError: true });
  if (res === null) {
    const e = asApiError(store.lastError, store.error || "沒有成功，請再試一次。") ?? asApiError(null, "沒有成功，請再試一次。");
    if (e) rowError.value = { eventId: it.event_id, error: e };
    return;
  }
  if (a.verb === "complete_manually" && res.result) {
    await router.push(`/erp/accounting/vouchers/${encodeURIComponent(res.result)}`);
    return;
  }
  notice.value = `${it.doc_no ?? "這筆"}：已完成「${a.label}」。`;
  await load();
}
</script>

<template>
  <div class="ppage" data-testid="page-acc-posting-pending">
    <PageHead code="PND" title="入帳待處理" lead="單據已經過帳、但系統沒辦法自動產生傳票的項目。照每一列的說明處理完，帳才會完整。" />
    <p v-if="notice" class="acc-notice" role="status" data-testid="pending-notice">{{ notice }}</p>
    <section v-for="n in notices" :key="n.code" class="ppage__section" role="alert" :data-testid="`pending-notice-${n.code}`">
      <p class="acc-pend__msg">{{ n.message }}</p>
      <PlainError :error="noticeError" testid="pending-notice-error" />
      <div class="ppage__actions">
        <button v-for="a in n.actions" :key="a.verb" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`pending-notice-${a.verb}`" @click="runNotice(a)">{{ a.label }}</button>
      </div>
    </section>
    <section class="ppage__section">
      <PlainError :error="loadError" testid="pending-load-error" />
      <!-- 有後端的提醒（例如補傳票沒有完成）時，不說「所有單據都已經入帳」 -->
      <p v-if="!loading && !loadError && items.length === 0 && notices.length === 0" class="ppage__empty" data-testid="pending-empty">目前沒有待處理的項目，所有單據都已經入帳。</p>
      <ul class="ppage__list">
        <li v-for="it in items" :key="it.event_id" class="ppage__row acc-pend" :data-testid="`pending-${it.event_id}`">
          <div class="ppage__main">
            <span class="ppage__name">
              <template v-if="it.event_type_label">{{ it.event_type_label }} </template>
              <RouterLink v-if="it.doc_kind && it.doc_id && docPath(it.doc_kind, it.doc_id)" :to="docPath(it.doc_kind, it.doc_id)!" :data-testid="`pending-${it.event_id}-doc`">{{ it.doc_no }}</RouterLink>
              <span v-else>{{ it.doc_no }}</span>
            </span>
            <span class="acc-pend__msg" :data-testid="`pending-${it.event_id}-message`">{{ it.message }}</span>
            <span class="ppage__meta">單據日期 {{ it.occurred_on }} · 已等 {{ it.age_days }} 天 · 試過 {{ it.attempts }} 次</span>
            <PlainError v-if="rowError?.eventId === it.event_id" :error="rowError.error" :testid="`pending-${it.event_id}-error`" />
          </div>
          <div class="ppage__actions">
            <template v-for="a in visible(it)" :key="a.verb">
              <RouterLink v-if="a.to" :to="a.to" class="btn btn--sm" :data-testid="`pending-${it.event_id}-${a.verb}`">{{ a.label }}</RouterLink>
              <button v-else type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`pending-${it.event_id}-${a.verb}`" @click="run(it, a)">{{ a.label }}</button>
            </template>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-pend__msg {
  overflow-wrap: anywhere;
}
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
