<script setup lang="ts">
import { onMounted, ref } from "vue";
import { get } from "../../api/client";
import type { CompanyEngagement, MutationResult, OutgoingInvite } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import EngagementInvites from "./EngagementInvites.vue";
import { COMPANY_API, ENGAGEMENT_MAIL_DEFERRED } from "./production";

/**
 * 委任記帳（公司端，老闆與會計）：邀請記帳事務所、撤回還沒被接受的邀請、
 * 接受或拒絕事務所寄來的邀請，以及結束進行中的委任。
 * 公司自己寄出、對方還沒接受的邀請只出現在寄出紀錄（只有 email），不會出現在委任清單。
 */
const store = useWorkspaceStore();

const engagements = ref<CompanyEngagement[]>([]);
const outgoing = ref<OutgoingInvite[]>([]);
const loadError = ref("");
const error = ref("");
const sent = ref("");
const ending = ref<string | null>(null);
const invites = ref<InstanceType<typeof EngagementInvites> | null>(null);

const STATUS: Record<CompanyEngagement["status"], string> = {
  pending: "等你回覆",
  active: "委任中",
  declined: "已拒絕",
  ended: "已結束",
};

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const res = await get<{ engagements: CompanyEngagement[]; outgoing: OutgoingInvite[] }>(COMPANY_API.engagements);
    engagements.value = res.engagements ?? [];
    outgoing.value = res.outgoing ?? [];
  } catch (err) {
    loadError.value = authErrorMessage(err);
  }
}
onMounted(load);

async function write(path: string, body: unknown): Promise<MutationResult | null> {
  error.value = "";
  const res = await store.run("POST", path, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? authErrorMessage(store.lastError) : store.error;
    return null;
  }
  await load();
  return res;
}

async function invite(email: string): Promise<void> {
  sent.value = "";
  const res = await write(`${COMPANY_API.engagements}/invite`, { email });
  if (res) {
    sent.value = res.mail_deferred
      ? `${ENGAGEMENT_MAIL_DEFERRED}。對方接受之後，事務所的名稱才會出現在下方的委任清單。`
      : `已寄出給 ${email}。對方接受之後，事務所的名稱才會出現在下方的委任清單。`;
    invites.value?.clear();
  }
}

async function revoke(inviteId: string): Promise<void> {
  await write(`${COMPANY_API.engagements}/invites/${encodeURIComponent(inviteId)}/revoke`, {});
}

async function act(e: CompanyEngagement, op: "accept" | "decline" | "end"): Promise<void> {
  ending.value = null;
  await write(`${COMPANY_API.engagements}/${encodeURIComponent(e.id)}/${op}`, {});
}
</script>

<template>
  <div class="ppage" data-testid="page-engagements">
    <PageHead code="COMPANY · BOOKKEEPING" title="委任記帳" lead="請記帳事務所幫你記帳。事務所會以「記帳士」的身分進入公司，處理記帳、收付款與對帳、月結年結與營業稅申報。" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="engagements-error">{{ error }}</p>

    <section class="ppage__section">
      <h2 class="ppage__section-title">委任清單</h2>
      <p v-if="engagements.length === 0" class="ppage__empty">還沒有委任的記帳事務所。</p>
      <ul v-else class="ppage__list">
        <li v-for="e in engagements" :key="e.id" class="ppage__row" :data-testid="`engagement-${e.id}`">
          <div class="ppage__main">
            <span class="ppage__name">{{ e.firm.name }}</span>
            <span class="ppage__meta">
              <template v-if="e.status === 'pending'">{{ formatDateTime(e.created_at) }} 邀請你委任</template>
              <template v-else-if="e.activated_at">{{ formatDateTime(e.activated_at) }} 開始委任</template>
              <template v-if="e.ended_at"> · {{ formatDateTime(e.ended_at) }} 結束</template>
            </span>
          </div>
          <span class="badge" :class="{ 'badge--warn': e.status === 'pending', 'badge--ok': e.status === 'active', 'badge--muted': e.status === 'ended' || e.status === 'declined' }">
            {{ STATUS[e.status] ?? e.status }}
          </span>
          <div class="ppage__actions">
            <template v-if="e.status === 'pending'">
              <button type="button" class="btn btn--sm btn--primary" :disabled="store.busy" :data-testid="`engagement-accept-${e.id}`" @click="act(e, 'accept')">接受</button>
              <button type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`engagement-decline-${e.id}`" @click="act(e, 'decline')">拒絕</button>
            </template>
            <template v-else-if="e.status === 'active'">
              <button v-if="ending !== e.id" type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`engagement-end-${e.id}`" @click="ending = e.id">
                結束委任
              </button>
              <template v-else>
                <span class="ppage__meta">結束後事務所就不能再進入公司。</span>
                <button type="button" class="btn btn--sm btn--danger" :disabled="store.busy" :data-testid="`engagement-end-confirm-${e.id}`" @click="act(e, 'end')">確定結束</button>
                <button type="button" class="btn btn--sm btn--ghost" @click="ending = null">先不要</button>
              </template>
            </template>
          </div>
        </li>
      </ul>
    </section>

    <EngagementInvites ref="invites" :items="outgoing" :busy="store.busy" recipient="記帳事務所負責人" :sent="sent" @invite="invite" @revoke="revoke" />
  </div>
</template>

<style scoped src="./prod.css"></style>
