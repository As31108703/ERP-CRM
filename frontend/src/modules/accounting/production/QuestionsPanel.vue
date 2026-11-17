<script setup lang="ts">
import { onMounted, reactive, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../api/client";
import type { QuestionOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { asApiError } from "./components/accountingApi";
import { actionOf, BK_API, fetchOpenQuestions } from "./components/bookkeeperApi";
import { inAppPath } from "./components/links";
import PlainError from "./components/PlainError.vue";

/**
 * 公司首頁的待辦：記帳士還沒得到回覆的詢問（「記帳士問：這筆 8,000 元的支出是什麼？」）。
 * 回覆按鈕只照後端的 `reply` 動作（有權限才有）；回覆送出後這筆會回到記帳士的清單。
 * 讀不到時不顯示（首頁只是摘要）。
 */
const store = useWorkspaceStore();
const items = shallowRef<QuestionOut[]>([]);
const replying = reactive<{ id: string; text: string }>({ id: "", text: "" });
const error = ref<ApiError | null>(null);
const notice = ref("");

async function load(): Promise<void> {
  try {
    items.value = await fetchOpenQuestions();
  } catch {
    items.value = [];
  }
}

function open(q: QuestionOut): void {
  replying.id = q.id;
  replying.text = "";
  error.value = null;
  notice.value = "";
}

async function reply(): Promise<void> {
  if (store.busy) return;
  error.value = null;
  const text = replying.text.trim();
  if (!text) {
    error.value = asApiError(null, "請寫下回覆內容。");
    return;
  }
  const res = await store.run("POST", BK_API.questionReply(replying.id), { text }, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有送出，請再試一次。");
    return;
  }
  replying.id = "";
  notice.value = "已回覆記帳士。";
  await load();
}

onMounted(load);
</script>

<template>
  <section v-if="items.length || notice" class="ppage__section" data-testid="home-questions">
    <h2 class="ppage__section-title">記帳士的詢問</h2>
    <p v-if="notice" class="ppage__ok" role="status" data-testid="question-ok">{{ notice }}</p>
    <ul class="ppage__list">
      <li v-for="q in items" :key="q.id" class="ppage__row" :data-testid="`question-${q.id}`">
        <div class="ppage__main">
          <span class="ppage__name" data-testid="question-text">記帳士問：{{ q.text }}</span>
          <span class="ppage__meta">
            <template v-if="q.asked_by_label">{{ q.asked_by_label }}</template>
            <template v-if="q.link && inAppPath(q.link.to)"> · <RouterLink :to="inAppPath(q.link.to)!">{{ q.link.label }}</RouterLink></template>
          </span>
          <span v-for="(r, i) in q.replies ?? []" :key="i" class="ppage__meta">回覆：{{ r.text }}<template v-if="r.by_label">（{{ r.by_label }}）</template></span>
        </div>
        <button v-if="actionOf(q.actions, 'reply') && replying.id !== q.id" type="button" class="btn btn--sm" :data-testid="`question-reply-${q.id}`" @click="open(q)">
          {{ actionOf(q.actions, "reply")!.label }}
        </button>
        <form v-if="replying.id === q.id" class="question-form" novalidate data-testid="question-form" @submit.prevent="reply">
          <label class="field">
            <span class="field__label">回覆內容</span>
            <textarea v-model="replying.text" rows="2" maxlength="500" data-testid="question-reply-text" />
          </label>
          <PlainError :error="error" testid="question-error" />
          <div class="ppage__actions">
            <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="question-reply-submit">送出</button>
            <button type="button" class="btn btn--ghost btn--sm" @click="replying.id = ''">取消</button>
          </div>
        </form>
      </li>
    </ul>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.question-form {
  flex-basis: 100%;
  display: grid;
  gap: 8px;
  max-width: 640px;
}
</style>
