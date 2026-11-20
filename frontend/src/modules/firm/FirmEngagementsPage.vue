<script setup lang="ts">
import { computed, reactive, ref, watch } from "vue";
import { accountPost } from "../../api/client";
import type { FirmClient } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import EngagementInvites from "../company/EngagementInvites.vue";
import { ENGAGEMENT_MAIL_DEFERRED, FIRM_API } from "../company/production";
import PageHead from "../shared/PageHead.vue";
import { useFirm } from "./useFirm";

/**
 * 委任與邀請（事務所負責人）：
 * - 收到的邀請：公司寄來的委任，可以接受或拒絕；
 * - 委任中的客戶：指派負責的同仁、結束委任；
 * - 寄出的邀請：寄給客戶公司的老闆。對方接受之前只顯示自己填的 email，可以撤回。
 */
const { firmId, detail, clients, outgoing, loadError, isOwner, load } = useFirm({ clients: true });

const busy = ref(false);
const error = ref("");
const notice = ref("");
const sent = ref("");
const ending = ref<string | null>(null);
const invites = ref<InstanceType<typeof EngagementInvites> | null>(null);
/** 每筆委任勾選的同仁（engagement_id → account_id[]）。 */
const picks = reactive<Record<string, string[]>>({});

const inbox = computed(() => clients.value.filter((c) => c.engagement_status === "pending" && c.initiated_by === "company"));
const active = computed(() => clients.value.filter((c) => c.engagement_status === "active"));
const staff = computed(() => (detail.value?.members ?? []).filter((m) => m.role === "firm_staff"));
const base = computed(() => FIRM_API.firm(firmId.value));

watch(
  clients,
  (list) => {
    for (const c of list) picks[c.engagement_id] = [...(c.assignees ?? [])];
  },
  { immediate: true },
);

async function write(path: string, body: unknown, done: string): Promise<{ mail_deferred?: boolean } | null> {
  if (busy.value) return null;
  busy.value = true;
  error.value = "";
  notice.value = "";
  try {
    const res = await accountPost<{ mail_deferred?: boolean } | undefined>(path, body);
    notice.value = done;
    await load();
    return res ?? {};
  } catch (err) {
    error.value = authErrorMessage(err);
    return null;
  } finally {
    busy.value = false;
  }
}

async function respond(c: FirmClient, op: "accept" | "decline" | "end"): Promise<void> {
  ending.value = null;
  const done = { accept: `已接受 ${c.name} 的委任。`, decline: `已拒絕 ${c.name} 的委任。`, end: `已結束 ${c.name} 的委任。` }[op];
  await write(`${base.value}/engagements/${encodeURIComponent(c.engagement_id)}/${op}`, {}, done);
}

async function assign(c: FirmClient): Promise<void> {
  await write(`${base.value}/engagements/${encodeURIComponent(c.engagement_id)}/assign`, { account_ids: [...(picks[c.engagement_id] ?? [])] }, `已更新 ${c.name} 的負責同仁。`);
}

async function invite(email: string): Promise<void> {
  sent.value = "";
  const res = await write(`${base.value}/engagements/invite`, { email }, "");
  if (res) {
    sent.value = res.mail_deferred
      ? `${ENGAGEMENT_MAIL_DEFERRED}。對方接受之後，那家公司才會出現在你的客戶清單。`
      : `已寄出給 ${email}。對方接受之後，那家公司才會出現在你的客戶清單。`;
    invites.value?.clear();
  }
}

async function revoke(inviteId: string): Promise<void> {
  await write(`${base.value}/engagements/invites/${encodeURIComponent(inviteId)}/revoke`, {}, "已撤回邀請。");
}

function staffName(id: string): string {
  const m = detail.value?.members.find((x) => x.account_id === id);
  return m ? m.display_name || m.email : "";
}
</script>

<template>
  <div class="ppage" data-testid="page-firm-engagements">
    <PageHead code="FIRM · ENGAGEMENTS" title="委任與邀請" lead="和客戶公司建立委任：可以由你寄出邀請，也可以接受公司寄來的邀請。" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="detail && !isOwner" class="ppage__empty">只有事務所負責人可以管理委任。</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="firm-engagements-error">{{ error }}</p>
    <p v-if="notice" class="ppage__ok" role="status">{{ notice }}</p>

    <template v-if="isOwner">
      <section class="ppage__section">
        <h2 class="ppage__section-title">收到的邀請</h2>
        <p v-if="inbox.length === 0" class="ppage__empty">目前沒有公司邀請你們委任。</p>
        <ul v-else class="ppage__list" data-testid="firm-inbox">
          <li v-for="c in inbox" :key="c.engagement_id" class="ppage__row">
            <div class="ppage__main">
              <span class="ppage__name">{{ c.name }}</span>
              <span class="ppage__meta">統一編號 <span class="num">{{ c.tax_id }}</span> · {{ formatDateTime(c.created_at) }} 邀請</span>
            </div>
            <div class="ppage__actions">
              <button type="button" class="btn btn--sm btn--primary" :disabled="busy" :data-testid="`engagement-accept-${c.engagement_id}`" @click="respond(c, 'accept')">接受</button>
              <button type="button" class="btn btn--sm btn--ghost" :disabled="busy" :data-testid="`engagement-decline-${c.engagement_id}`" @click="respond(c, 'decline')">拒絕</button>
            </div>
          </li>
        </ul>
      </section>

      <section class="ppage__section">
        <h2 class="ppage__section-title">委任中的客戶</h2>
        <p class="ppage__lead">勾選負責的同仁，同仁就能從自己的客戶清單進入這家公司。你自己隨時都能進入。</p>
        <p v-if="active.length === 0" class="ppage__empty">還沒有委任中的客戶。</p>
        <ul v-else class="ppage__list">
          <li v-for="c in active" :key="c.engagement_id" class="ppage__row" :data-testid="`firm-client-${c.engagement_id}`">
            <div class="ppage__main">
              <span class="ppage__name">{{ c.name }}</span>
              <span class="ppage__meta">
                負責同仁：{{ (c.assignees ?? []).map(staffName).filter(Boolean).join("、") || "還沒指派" }}
              </span>
            </div>
            <fieldset class="ppage__checks">
              <legend class="sr-only">負責同仁</legend>
              <span v-if="staff.length === 0" class="ppage__meta">還沒有同仁，可以到「事務所同仁」邀請。</span>
              <label v-for="m in staff" :key="m.account_id" class="ppage__check">
                <input v-model="picks[c.engagement_id]" type="checkbox" :value="m.account_id" :data-testid="`assign-${c.engagement_id}-${m.account_id}`" />
                {{ m.display_name || m.email }}
              </label>
            </fieldset>
            <div class="ppage__actions">
              <button v-if="staff.length" type="button" class="btn btn--sm" :disabled="busy" :data-testid="`assign-save-${c.engagement_id}`" @click="assign(c)">儲存指派</button>
              <button v-if="ending !== c.engagement_id" type="button" class="btn btn--sm btn--ghost" :disabled="busy" @click="ending = c.engagement_id">結束委任</button>
              <template v-else>
                <button type="button" class="btn btn--sm btn--danger" :disabled="busy" @click="respond(c, 'end')">確定結束</button>
                <button type="button" class="btn btn--sm btn--ghost" @click="ending = null">先不要</button>
              </template>
            </div>
          </li>
        </ul>
      </section>

      <EngagementInvites ref="invites" :items="outgoing" :busy="busy" recipient="客戶公司老闆" :sent="sent" @invite="invite" @revoke="revoke" />
    </template>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
