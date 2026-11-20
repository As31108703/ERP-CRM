<script setup lang="ts">
import { ref } from "vue";
import { accountPost, accountWrite } from "../../api/client";
import type { FirmMember } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { FIRM_API, INVITE_MAIL_DEFERRED } from "../company/production";
import PageHead from "../shared/PageHead.vue";
import { useFirm } from "./useFirm";

/** 事務所同仁：大家都看得到名單；負責人可以邀請同仁與移出同仁。 */
const auth = useAuthStore();
const { firmId, detail, loadError, isOwner, load } = useFirm();

const email = ref("");
const busy = ref(false);
const error = ref("");
const notice = ref("");
const confirming = ref<string | null>(null);

async function run<T>(call: () => Promise<T>, done: string | ((res: T) => string)): Promise<boolean> {
  if (busy.value) return false;
  busy.value = true;
  error.value = "";
  notice.value = "";
  try {
    const res = await call();
    notice.value = typeof done === "function" ? done(res) : done;
    await load();
    return true;
  } catch (err) {
    error.value = authErrorMessage(err);
    return false;
  } finally {
    busy.value = false;
  }
}

async function invite(): Promise<void> {
  const value = email.value.trim();
  if (!value) {
    error.value = "請填寫同仁的 email。";
    return;
  }
  const ok = await run(
    () => accountPost<{ status: string; mail_deferred?: boolean }>(`${FIRM_API.firm(firmId.value)}/members/invite`, { email: value }),
    (res) => (res?.mail_deferred ? `${INVITE_MAIL_DEFERRED}。` : `邀請信已寄到 ${value}。對方登入後點信中的連結就能加入。`),
  );
  if (ok) email.value = "";
}

async function remove(m: FirmMember): Promise<void> {
  confirming.value = null;
  await run(() => accountWrite("DELETE", `${FIRM_API.firm(firmId.value)}/members/${encodeURIComponent(m.account_id)}`), `已將 ${m.display_name || m.email} 移出事務所。`);
  // 移出自己之後，事務所會從帳號的清單中消失
  if (m.account_id === auth.account?.id) await auth.me().catch(() => null);
}
</script>

<template>
  <div class="ppage" data-testid="page-firm-members">
    <PageHead code="FIRM · STAFF" title="事務所同仁" :lead="detail ? `${detail.firm.name}的成員。` : '事務所的成員。'" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>

    <section v-if="isOwner" class="ppage__section">
      <h2 class="ppage__section-title">邀請同仁</h2>
      <form class="ppage__inline" novalidate data-testid="firm-invite-form" @submit.prevent="invite">
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="email" type="email" autocomplete="off" maxlength="254" data-testid="firm-invite-email" />
        </label>
        <button type="submit" class="btn btn--primary" :disabled="busy">寄出邀請</button>
      </form>
    </section>

    <section v-if="detail" class="ppage__section">
      <h2 class="ppage__section-title">成員（{{ detail.members.length }}）</h2>
      <ul class="ppage__list">
        <li v-for="m in detail.members" :key="m.account_id" class="ppage__row">
          <div class="ppage__main">
            <span class="ppage__name">{{ m.display_name || m.email }}</span>
            <span class="ppage__meta">{{ m.email }} · {{ formatDateTime(m.joined_at) }} 加入</span>
          </div>
          <span class="badge badge--accent">{{ m.role_label || m.role }}</span>
          <div v-if="isOwner && m.role === 'firm_staff'" class="ppage__actions">
            <button v-if="confirming !== m.account_id" type="button" class="btn btn--sm btn--ghost" :disabled="busy" @click="confirming = m.account_id">移出</button>
            <template v-else>
              <button type="button" class="btn btn--sm btn--danger" :disabled="busy" @click="remove(m)">確定移出</button>
              <button type="button" class="btn btn--sm btn--ghost" @click="confirming = null">先不要</button>
            </template>
          </div>
        </li>
      </ul>
    </section>

    <section v-if="isOwner && detail?.invitations?.length" class="ppage__section">
      <h2 class="ppage__section-title">等待加入的邀請</h2>
      <ul class="ppage__list">
        <li v-for="inv in detail.invitations" :key="inv.id" class="ppage__row">
          <span class="ppage__name">{{ inv.email }}</span>
          <span class="ppage__meta">{{ formatDateTime(inv.expires_at) }} 前有效</span>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
