<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import type { LogAccount, LogCarrier } from "../../../api/types";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import WorkerBanner from "../../shared/production/WorkerBanner.vue";
import "../../shared/production/erp.css";
import CvsBatchPanel from "./CvsBatchPanel.vue";
import HomeDeliveryPanel from "./HomeDeliveryPanel.vue";
import { ACCOUNT_WIZARD_PATH, fetchCarriers, fetchLogAccounts } from "./logisticsApi";
import PlatformLogisticsPanel from "./PlatformLogisticsPanel.vue";

/**
 * 出貨頁（`/erp/logistics/shipping`，`logistics:read`）：上方是物流帳號（名稱、物流服務、狀態都是後端的
 * `*_label`；憑證只顯示有沒有設定與末四碼），下方分頁「超商」「宅配」「平台物流」（`?tab=`）。
 * 寫入按鈕依權限（`logistics:write` 出貨、`logistics:manage` 新增物流帳號）。
 */
const route = useRoute();
const router = useRouter();
const { can } = usePermissions();

type Tab = "cvs" | "home" | "platform";
const TABS: { key: Tab; title: string }[] = [
  { key: "cvs", title: "超商" },
  { key: "home", title: "宅配" },
  { key: "platform", title: "平台物流" },
];
const tab = computed<Tab>(() => TABS.find((t) => t.key === route.query.tab)?.key ?? "cvs");
function setTab(next: Tab): void {
  void router.replace({ query: { ...route.query, tab: next === "cvs" ? undefined : next } });
}

const accounts = ref<LogAccount[]>([]);
const carriers = ref<LogCarrier[]>([]);
const loaded = ref(false);
const error = ref("");

async function loadAccounts(): Promise<void> {
  error.value = "";
  try {
    accounts.value = await fetchLogAccounts();
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

onMounted(() => {
  void loadAccounts();
  fetchCarriers()
    .then((c) => (carriers.value = c))
    .catch(() => (carriers.value = []));
});
</script>

<template>
  <div class="ppage" data-testid="page-shipping">
    <PageHead code="SHP" title="出貨" lead="建立超商寄件單、帶回宅配單號，平台物流的貨態也在這裡看。" />
    <WorkerBanner message="背景工作暫停中，寄件單建立與貨態更新會延後，請聯絡系統管理員。" />

    <section class="ppage__section" data-testid="shipping-accounts">
      <div class="ship-head">
        <h2 class="ppage__section-title">物流帳號</h2>
        <RouterLink v-if="can('logistics:manage')" :to="ACCOUNT_WIZARD_PATH" class="btn btn--sm" data-testid="shipping-add-account">新增物流帳號</RouterLink>
      </div>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!accounts.length" class="ppage__empty">還沒有物流帳號。超商寄件單要先新增綠界物流帳號；黑貓、新竹可以直接帶回單號。</p>
      <ul class="ppage__list">
        <li v-for="a in accounts" :key="a.id" class="ppage__row" :data-testid="`shipping-account-${a.id}`">
          <span class="ppage__main">
            <span class="ppage__name">{{ a.display_name }}</span>
            <span class="ppage__meta">
              {{ a.provider_label }}・{{ a.connection_label }}・{{ a.status_label }}<template v-if="a.services.length">・{{ a.services.map((s) => s.label).join("、") }}</template><template v-if="a.credential">・API 憑證{{ a.credential.configured ? `已設定（末四碼 ${a.credential.last4 ?? "—"}）` : "尚未設定" }}</template>
            </span>
            <span v-if="a.push_reachable === false && a.capabilities.includes('status_poll')" class="ppage__meta" data-testid="shipping-poll-note">貨態每 6 小時查詢一次。</span>
          </span>
        </li>
      </ul>
    </section>

    <section class="ppage__section">
      <div class="ship-tabs" role="tablist">
        <button
          v-for="t in TABS"
          :key="t.key"
          type="button"
          role="tab"
          class="btn btn--sm"
          :class="{ 'btn--primary': tab === t.key }"
          :aria-selected="tab === t.key"
          :data-testid="`shipping-tab-${t.key}`"
          @click="setTab(t.key)"
        >
          {{ t.title }}
        </button>
      </div>
      <CvsBatchPanel v-if="tab === 'cvs'" :accounts="accounts" :carriers="carriers" />
      <HomeDeliveryPanel v-else-if="tab === 'home'" :carriers="carriers" />
      <PlatformLogisticsPanel v-else />
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.ship-head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}
.ship-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
</style>
