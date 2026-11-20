<script setup lang="ts">
import { computed } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { LimitsWarning } from "../api/types";
import { useAuthStore } from "../stores/auth";
import { useLicenseStore } from "../stores/license";
import { useLimitsStore } from "../stores/limits";
import { useWorkspaceStore } from "../stores/workspace";

/**
 * 唯讀與上限提示（`/api/v1/limits`）：
 * - 唯讀時照登後端的 `message`（例如「試用已結束，目前只能查詢與匯出…」）；停止訂閱（`cancelled`）
 *   另說明「還有 N 天可以下載完整資料」；
 * - 可以寫入但後端有提醒（試用倒數、帳單逾期、已申請停止訂閱）時以提示色顯示同一句；
 * - 用量達上限 80% 以上的集合：「商品已用 8／10 筆（80%）」（集合名稱由後端給）。
 * 支援模式由支援色帶說明，這裡不顯示。
 */
const auth = useAuthStore();
const limits = useLimitsStore();
const store = useWorkspaceStore();
const route = useRoute();

const data = computed(() => (auth.isProduction && !auth.isSupport ? limits.data : null));
const readOnly = computed(() => data.value?.write_allowed === false);
// 自架版的授權到期提示由授權色帶負責（只給該看的人，寬限期用紅色），這裡不重複顯示
const license = useLicenseStore();
// 自架版在授權狀態讀到（或讀取失敗）之前也先不顯示，避免該只給老闆與會計看的剩餘天數先閃出來
const licenseOwns = computed(() => auth.deployment === "self_hosted" && (!license.settled || license.ownsNotice));
const message = computed(() => (readOnly.value ? limits.readOnlyMessage : licenseOwns.value ? null : (data.value?.message ?? null)));
const daysLeft = computed(() => {
  const d = data.value;
  return d && readOnly.value && d.read_only_reason === "cancelled" && typeof d.days_left === "number" ? d.days_left : null;
});
const warnings = computed(() => data.value?.warnings ?? []);
const visible = computed(() => Boolean(message.value) || warnings.value.length > 0);

/** 老闆（`billing:manage`）在訂閱已啟用的雲端版看得到「方案與帳單」的捷徑；已經在那一頁時不顯示。 */
const billingLink = computed(
  () =>
    auth.isCloud &&
    (store.companyView?.permissions ?? []).includes("billing:manage") &&
    (store.companyView?.nav_features ?? []).includes("billing") &&
    route.name !== "company-billing" &&
    (readOnly.value || Boolean(message.value)),
);

/**
 * 自架版授權過期轉唯讀後，授權色帶不再顯示：老闆（`license:manage`）在唯讀色帶看得到
 * 「前往系統授權」，好上傳新的授權檔；已經在那一頁時不顯示。
 */
const licenseLink = computed(
  () =>
    auth.deployment === "self_hosted" &&
    readOnly.value &&
    (store.companyView?.permissions ?? []).includes("license:manage") &&
    route.name !== "company-license",
);

function percent(w: LimitsWarning): number {
  return w.limit > 0 ? Math.floor((w.count * 100) / w.limit) : 100;
}
</script>

<template>
  <section
    v-if="visible"
    class="rob"
    :class="readOnly ? 'rob--locked' : 'rob--notice'"
    role="status"
    aria-live="polite"
    data-testid="read-only-band"
  >
    <span class="rob__tag" aria-hidden="true">{{ readOnly ? "唯讀" : "提醒" }}</span>
    <div class="rob__body">
      <p v-if="message" class="rob__msg" data-testid="read-only-message">{{ message }}</p>
      <p v-if="daysLeft !== null" class="rob__msg" data-testid="read-only-days">還有 {{ daysLeft }} 天可以下載完整資料</p>
      <ul v-if="warnings.length" class="rob__usage">
        <li v-for="w in warnings" :key="w.collection" data-testid="usage-warning">
          {{ w.label }}已用 <span class="num">{{ w.count }}</span>／<span class="num">{{ w.limit }}</span> 筆（<span class="num">{{ percent(w) }}</span>%）
        </li>
      </ul>
    </div>
    <RouterLink v-if="billingLink" to="/company/billing" class="btn btn--sm rob__link" data-testid="read-only-billing">
      前往方案與帳單
    </RouterLink>
    <RouterLink v-if="licenseLink" to="/company/license" class="btn btn--sm rob__link" data-testid="read-only-license">
      前往系統授權
    </RouterLink>
  </section>
</template>

<style scoped>
.rob {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  margin-bottom: var(--gap);
  padding: 10px 14px;
  border-left: 3px solid var(--warn);
  background: color-mix(in srgb, var(--warn) 10%, var(--surface));
  overflow-wrap: anywhere;
}
.rob--locked {
  border-left-color: var(--danger);
  background: color-mix(in srgb, var(--danger) 9%, var(--surface));
}
.rob__tag {
  flex: none;
  padding: 2px 8px;
  border: 1px solid currentColor;
  font-size: 0.75rem;
  letter-spacing: 0.1em;
  color: var(--warn);
}
.rob--locked .rob__tag {
  color: var(--danger);
}
.rob__body {
  flex: 1 1 240px;
  min-width: 0;
  display: grid;
  gap: 4px;
}
.rob__msg {
  margin: 0;
}
.rob__usage {
  margin: 0;
  padding-left: 1.2em;
}
.rob__link {
  flex: none;
}
</style>
