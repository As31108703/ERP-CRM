<script setup lang="ts">
import { nextTick, onMounted, ref, shallowRef, watch } from "vue";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import { errorText, get, operator, PLATFORM_API, write, type OperatorRow, type OperatorsView } from "../platformApi";

/**
 * 營運人員管理（`operators.manage`，管理員）：邀請新的營運人員（email 與角色，角色選項照登後端）、
 * 尚未接受的邀請、停用營運人員（兩段按鈕，換按鈕時焦點跟著移動）。
 * 邀請信沒有寄出時（`result.mail_sent` 為 false）邀請照樣建立，照登後端的說明（`result.mail_hint`）。
 * 邀請與停用都是敏感操作，後端要求重新輸入驗證碼時開重新驗證對話框。
 */
const view = shallowRef<OperatorsView | null>(null);
const loadError = ref("");
const error = ref("");
const done = ref("");
const warn = ref("");
const resultEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    view.value = await get<OperatorsView>(PLATFORM_API.operators);
  } catch (err) {
    loadError.value = errorText(err);
  }
}
onMounted(load);

const email = ref("");
const role = ref("");
const busy = ref(false);
watch(view, (v) => {
  if (v && !v.role_options.some((o) => o.value === role.value)) role.value = v.role_options[0]?.value ?? "";
});

async function focusResult(): Promise<void> {
  await nextTick();
  resultEl.value?.focus();
}

async function invite(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  done.value = "";
  warn.value = "";
  const address = email.value.trim();
  if (!address || !role.value) {
    error.value = "請填寫 email 並選擇角色。";
    return;
  }
  busy.value = true;
  try {
    const res = await write<{ invite_id: string; mail_sent: boolean; mail_hint?: string | null }>("POST", PLATFORM_API.operators, {
      email: address,
      role: role.value,
    });
    email.value = "";
    if (res.result.mail_sent) done.value = `已寄出邀請信給 ${address}，連結 72 小時內有效。`;
    else warn.value = `${address}：${res.result.mail_hint ?? "邀請已建立，但邀請信沒有寄出。"}`;
    await load();
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
  await focusResult();
}

// ── 停用（兩段按鈕） ──
const confirming = ref<string | null>(null);
const buttons = new Map<string, HTMLButtonElement>();
function bindButton(key: string) {
  return (el: unknown) => {
    if (el instanceof HTMLButtonElement) buttons.set(key, el);
    else buttons.delete(key);
  };
}
async function ask(id: string | null, focusKey: string): Promise<void> {
  confirming.value = id;
  await nextTick();
  buttons.get(focusKey)?.focus();
}
async function disable(row: OperatorRow): Promise<void> {
  if (busy.value) return;
  busy.value = true;
  error.value = "";
  done.value = "";
  warn.value = "";
  try {
    await write("POST", PLATFORM_API.disableOperator(row.id), {});
    done.value = `已停用 ${row.display_name}，這位營運人員的登入與支援檢視立刻失效。`;
    await load();
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
    confirming.value = null;
  }
  await focusResult();
}
</script>

<template>
  <div class="pf-page" data-testid="platform-operators">
    <PageHead code="PLATFORM · OPERATORS" title="營運人員" lead="邀請與停用平台營運人員。每位營運人員都要設定密碼與兩步驟驗證。" />
    <p v-if="loadError" class="pf-error" role="alert" data-testid="operators-error">{{ loadError }}</p>
    <div ref="resultEl" tabindex="-1" class="pf-result">
      <p v-if="error" class="pf-error" role="alert" data-testid="operators-action-error">{{ error }}</p>
      <p v-if="done" class="pf-ok" role="status" data-testid="operators-done">{{ done }}</p>
      <p v-if="warn" class="pf-warn" role="alert" data-testid="operators-mail-warning">{{ warn }}</p>
    </div>

    <section v-if="view" class="pf-section" data-testid="operators-invite">
      <h2 class="pf-section__title">邀請營運人員</h2>
      <form class="pf-filters" novalidate @submit.prevent="invite">
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="email" type="email" autocomplete="off" maxlength="254" required data-testid="operators-email" />
        </label>
        <label class="field">
          <span class="field__label">角色</span>
          <select v-model="role" required data-testid="operators-role">
            <option v-for="o in view.role_options" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
        </label>
        <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="operators-invite-submit">
          {{ busy ? "處理中…" : "寄出邀請" }}
        </button>
      </form>
    </section>

    <section v-if="view" class="pf-section" data-testid="operators-list">
      <h2 class="pf-section__title">營運人員</h2>
      <table class="pf-table">
        <caption class="sr-only">營運人員清單</caption>
        <thead>
          <tr>
            <th scope="col">名稱</th>
            <th scope="col">Email</th>
            <th scope="col">角色</th>
            <th scope="col">狀態</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="o in view.operators" :key="o.id" :data-testid="`operator-row-${o.id}`">
            <td data-label="名稱">{{ o.display_name }}</td>
            <td data-label="Email">{{ o.email }}</td>
            <td data-label="角色">{{ o.role_label }}</td>
            <td data-label="狀態">
              <span class="badge" :class="o.disabled_at ? 'badge--muted' : 'badge--ok'">
                {{ o.disabled_at ? `${formatDateTime(o.disabled_at)} 停用` : "使用中" }}
              </span>
            </td>
            <td data-label="操作">
              <div v-if="!o.disabled_at && o.email !== operator?.email" class="pf-actions">
                <button
                  v-if="confirming !== o.id"
                  :ref="bindButton(`ask-${o.id}`)"
                  type="button"
                  class="btn btn--sm btn--ghost"
                  :disabled="busy"
                  :data-testid="`operator-disable-${o.id}`"
                  @click="ask(o.id, `confirm-${o.id}`)"
                >
                  停用
                </button>
                <template v-else>
                  <span class="pf-lead">停用後不能再啟用。</span>
                  <button
                    :ref="bindButton(`confirm-${o.id}`)"
                    type="button"
                    class="btn btn--sm btn--danger"
                    :disabled="busy"
                    :data-testid="`operator-disable-confirm-${o.id}`"
                    @click="disable(o)"
                  >
                    確定停用
                  </button>
                  <button type="button" class="btn btn--sm btn--ghost" @click="ask(null, `ask-${o.id}`)">先不要</button>
                </template>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <section v-if="view" class="pf-section" data-testid="operators-invites">
      <h2 class="pf-section__title">尚未接受的邀請</h2>
      <p v-if="view.invites.length === 0" class="pf-empty">沒有尚未接受的邀請。</p>
      <table v-else class="pf-table">
        <caption class="sr-only">尚未接受的邀請</caption>
        <thead>
          <tr>
            <th scope="col">Email</th>
            <th scope="col">角色</th>
            <th scope="col">邀請時間</th>
            <th scope="col">連結到期</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="i in view.invites" :key="i.id">
            <td data-label="Email">{{ i.email }}</td>
            <td data-label="角色">{{ i.role_label }}</td>
            <td data-label="邀請時間">{{ formatDateTime(i.created_at) }}</td>
            <td data-label="連結到期">{{ formatDateTime(i.expires_at) }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
</template>

<style scoped>
.pf-result {
  display: grid;
  gap: 8px;
  outline: none;
}
.pf-result:empty {
  display: none;
}
</style>
