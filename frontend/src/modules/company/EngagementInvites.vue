<script setup lang="ts">
import { ref } from "vue";
import type { OutgoingInvite } from "../../api/types";
import { formatDateTime } from "../../lib/format";

/**
 * 委任邀請的寄出表單與寄出紀錄（公司端與事務所端共用）。
 * 對方接受之前只顯示自己填的 email 與狀態，不顯示也不暗示對方是誰、有沒有帳號；
 * 被拒絕的邀請也維持「等對方回覆」（後端不透露對方的回應）。
 */
defineProps<{
  items: OutgoingInvite[];
  busy: boolean;
  /** 收件人是誰（表單說明用），例如「事務所負責人」。 */
  recipient: string;
  sent: string;
}>();
const emit = defineEmits<{ invite: [email: string]; revoke: [inviteId: string] }>();

const email = ref("");
const error = ref("");

const STATUS: Record<OutgoingInvite["status"], { label: string; tone: string }> = {
  pending: { label: "等對方回覆", tone: "badge--warn" },
  accepted: { label: "已接受", tone: "badge--ok" },
  revoked: { label: "已撤回", tone: "badge--muted" },
};

function submit(): void {
  const value = email.value.trim();
  error.value = "";
  if (!value || !value.includes("@")) {
    error.value = "請填寫對方的 email。";
    return;
  }
  emit("invite", value);
}

/** 寄出成功後由父元件呼叫，清空表單。 */
function clear(): void {
  email.value = "";
}
defineExpose({ clear });
</script>

<template>
  <section class="ppage__section">
    <h2 class="ppage__section-title">寄出委任邀請</h2>
    <p class="ppage__lead">輸入{{ recipient }}的 email。對方接受之後，雙方就會出現在彼此的清單上。</p>
    <form class="ppage__inline" novalidate data-testid="engagement-invite-form" @submit.prevent="submit">
      <label class="field">
        <span class="field__label">對方的 Email</span>
        <input v-model="email" type="email" autocomplete="off" maxlength="254" data-testid="engagement-invite-email" />
      </label>
      <button type="submit" class="btn btn--primary" :disabled="busy" data-testid="engagement-invite-submit">寄出邀請</button>
    </form>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <p v-if="sent" class="ppage__ok" role="status" data-testid="engagement-invite-sent">{{ sent }}</p>

    <h3 class="ppage__section-title sub">寄出紀錄</h3>
    <p v-if="items.length === 0" class="ppage__empty">還沒有寄出過邀請。</p>
    <ul v-else class="ppage__list" data-testid="outgoing-list">
      <li v-for="i in items" :key="i.invite_id" class="ppage__row">
        <div class="ppage__main">
          <span class="ppage__name">{{ i.invitee_email }}</span>
          <span class="ppage__meta">{{ formatDateTime(i.sent_at) }} 寄出</span>
        </div>
        <span class="badge" :class="STATUS[i.status]?.tone">{{ STATUS[i.status]?.label ?? i.status }}</span>
        <button
          v-if="i.status === 'pending'"
          type="button"
          class="btn btn--sm btn--ghost"
          :disabled="busy"
          :data-testid="`outgoing-revoke-${i.invite_id}`"
          @click="emit('revoke', i.invite_id)"
        >
          撤回
        </button>
      </li>
    </ul>
  </section>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.sub {
  margin-top: 8px;
  font-size: 0.95rem;
}
</style>
