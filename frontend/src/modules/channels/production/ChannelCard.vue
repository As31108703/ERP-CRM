<script setup lang="ts">
import { computed } from "vue";
import type { ChnAccount } from "../../../api/types";
import { taipeiTime } from "../../einvoice/production/api";
import AccountManage from "../../shared/production/AccountManage.vue";
import { CHN_API, latestActivity } from "./channelsApi";

/**
 * 通路頁上方的一張卡片：平台（後端 `kind_label`）、賣場名稱、連線方式、最近同步或匯入時間與
 * 「需要處理 N 筆」（按下切到待處理分頁）。憑證只顯示有沒有設定與末四碼。
 * 管理按鈕（暫停、恢復同步、重新輸入平台憑證）照後端的 `actions`（見 `AccountManage`）；中斷或暫停之後
 * 在這裡恢復，平台拒絕憑證時在這裡重新輸入。動作完成後通知父元件重新讀取（`changed`）。
 */
const props = defineProps<{ account: ChnAccount }>();
const emit = defineEmits<{ attention: [id: string]; changed: [] }>();

/** 連線方式的名稱是後端的 `connection_label`（沒有時照原值顯示，不留白）。 */
const connectionText = computed(() => props.account.connection_label || props.account.connection);
const latest = computed(() => latestActivity(props.account));
/** 要特別提醒的連線狀態句是後端的 `status_notice`（一切正常時 null，卡片不多一行「同步中」）。 */
const statusNotice = computed(() => props.account.status_notice);
/** 平台憑證欄位（後端的 `credential_fields`，鍵名是 `key`）。 */
const credentialFields = computed(() => (props.account.credential_fields ?? []).map((f) => ({ name: f.key, label: f.label })));
</script>

<template>
  <article class="chn-card" :data-testid="`channel-card-${account.channel_account_id}`">
    <header class="chn-card__head">
      <span class="chn-card__platform">{{ account.kind_label }}</span>
    </header>
    <h3 class="chn-card__name">{{ account.display_name }}</h3>
    <p v-if="statusNotice" class="chn-card__meta chn-card__status" data-testid="channel-card-status">{{ statusNotice }}</p>
    <p class="chn-card__meta" data-testid="channel-card-connection">連線方式：{{ connectionText }}</p>
    <p class="chn-card__meta" data-testid="channel-card-latest">
      {{ latest ? `最近同步或匯入：${taipeiTime(latest)}` : "還沒有同步或匯入過" }}
    </p>
    <p v-if="account.credential" class="chn-card__meta">
      API 憑證：{{ account.credential.configured ? `已設定（末四碼 ${account.credential.last4 ?? "—"}）` : "尚未設定" }}
    </p>
    <button
      v-if="account.attention_count > 0"
      type="button"
      class="btn btn--sm chn-card__attention"
      :data-testid="`channel-card-attention-${account.channel_account_id}`"
      @click="emit('attention', account.channel_account_id)"
    >
      需要處理 {{ account.attention_count }} 筆
    </button>
    <p v-else class="chn-card__meta chn-card__ok">沒有需要處理的訂單</p>
    <AccountManage
      :actions="account.actions"
      :pause-url="CHN_API.pause(account.channel_account_id)"
      :resume-url="CHN_API.resume(account.channel_account_id)"
      :credentials-url="CHN_API.credentials(account.channel_account_id)"
      :fields="credentialFields"
      :configured="Boolean(account.credential?.configured)"
      pause-label="暫停同步"
      resume-label="恢復同步"
      :testid="`channel-card-${account.channel_account_id}`"
      @changed="emit('changed')"
    />
  </article>
</template>

<style scoped>
.chn-card {
  display: grid;
  gap: 4px;
  align-content: start;
  padding: 12px 14px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
}
.chn-card__head {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  justify-content: space-between;
}
.chn-card__platform {
  font-size: 0.8rem;
  color: var(--ink-dim);
}
.chn-card__status {
  font-weight: 600;
  color: var(--warn, var(--danger));
}
.chn-card__name {
  margin: 0;
  font-size: 1.05rem;
  overflow-wrap: anywhere;
}
.chn-card__meta {
  margin: 0;
  font-size: 0.85rem;
  overflow-wrap: anywhere;
}
.chn-card__ok {
  color: var(--ink-dim);
}
.chn-card__attention {
  justify-self: start;
  color: var(--warn, var(--danger));
  font-weight: 600;
}
</style>
