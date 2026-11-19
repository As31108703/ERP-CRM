<script setup lang="ts">
import { computed } from "vue";
import type { ChnAccount } from "../../../api/types";
import { taipeiTime } from "../../einvoice/production/api";
import { latestActivity } from "./channelsApi";

/**
 * 通路頁上方的一張卡片：平台（後端 `kind_label`）、賣場名稱、連線方式、最近同步或匯入時間與
 * 「需要處理 N 筆」（按下切到待處理分頁）。憑證只顯示有沒有設定與末四碼。
 */
const props = defineProps<{ account: ChnAccount }>();
const emit = defineEmits<{ attention: [id: string] }>();

/** 連線方式的名稱是後端的 `connection_label`（沒有時照原值顯示，不留白）。 */
const connectionText = computed(() => props.account.connection_label || props.account.connection);
const latest = computed(() => latestActivity(props.account));
/**
 * 連線狀態的一句話照後端的 `status_label` 顯示（暫停、中斷、有訂單寫不進去）；一切正常（`active`
 * 且沒有寫入失敗）時不顯示，避免每張卡片都多一行「同步中」。
 */
const statusNotice = computed(() => {
  const a = props.account;
  if (a.status === "active" && !a.ingest_failures) return null;
  return a.status_label || (a.status === "paused" ? "同步已暫停" : a.status);
});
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
