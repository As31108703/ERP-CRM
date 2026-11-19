<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";
import type { DevOptions } from "../../api/types";
import PageHead from "../shared/PageHead.vue";
import { erpErrorMessage } from "../shared/production/errors";
import WorkerBanner from "../shared/production/WorkerBanner.vue";
import "../shared/production/erp.css";
import ApiKeysPanel from "./ApiKeysPanel.vue";
import ConnectionSummary from "./ConnectionSummary.vue";
import DeliveriesPanel from "./DeliveriesPanel.vue";
import { DOCS_PATH, fetchOptions } from "./developerApi";
import SandboxSimulatePanel from "./SandboxSimulatePanel.vue";
import WebhooksPanel from "./WebhooksPanel.vue";

/**
 * 開發者頁（`/erp/developer` 正式、`/sandbox/developer` 模擬沙盒，以 `mode` 區分）。
 * 預設只給老闆看一句官網連線摘要與文件連結；金鑰、webhook 與投遞紀錄收在「進階」，
 * 展開時才掛上（才讀取），收起或離開頁面時連同只顯示一次的金鑰原文一起卸下。
 * 選項（權限範圍、webhook 事件）由這一頁讀一次，以 prop 傳給各區塊。
 * 沙盒另有「模擬出貨」（只在模擬模式，見 `SandboxSimulatePanel`）。
 */
const props = defineProps<{ mode: "production" | "sandbox" }>();
const sandbox = computed(() => props.mode === "sandbox");

const advanced = ref(false);
const options = ref<DevOptions>({ scopes: [], webhook_events: [], channel_accounts: [], rotation_note: "" });
const optionsError = ref("");
let optionsLoaded = false;
/** 送出測試事件、重新啟用之後讓投遞紀錄重新讀取。 */
const deliveriesToken = ref(0);

async function loadOptions(): Promise<void> {
  optionsError.value = "";
  try {
    options.value = await fetchOptions();
    optionsLoaded = true;
  } catch (err) {
    optionsError.value = erpErrorMessage(err);
  }
}

/** 讀選項期間按鈕停用：連按兩下不會一開一關（T4 審查 M6）。 */
const toggling = ref(false);

async function toggleAdvanced(): Promise<void> {
  if (toggling.value) return;
  // 先決定要變成什麼，再讀選項：讀選項時又按一次也不會翻回去
  const next = !advanced.value;
  toggling.value = true;
  try {
    // 先讀好選項再展開，建立金鑰的預設勾選才不會是空的
    if (next && !optionsLoaded) await loadOptions();
    advanced.value = next;
  } finally {
    toggling.value = false;
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-developer">
    <PageHead code="DEV" title="開發者" lead="讓自家官網自動把訂單送進來，並在出貨、開立發票時收到通知。" />
    <p v-if="sandbox" class="erp-void dev-sandbox" role="note" data-testid="sandbox-banner">
      這是沙盒，資料會被清除。沙盒工作區閒置會被清除，金鑰也會一起失效。
    </p>
    <WorkerBanner message="背景同步暫停中，請聯絡系統管理員。" />

    <ConnectionSummary />

    <section class="ppage__section dev-docs">
      <h2 class="ppage__section-title">交給官網工程師</h2>
      <p class="ppage__lead">串接文件不需要登入，可以直接把網址傳給工程師：快速開始、每個端點、錯誤代碼與簽章驗證範例都在裡面。</p>
      <RouterLink :to="DOCS_PATH" class="btn btn--primary dev-docs__link" data-testid="dev-docs-link">打開串接文件</RouterLink>
    </section>

    <button
      type="button"
      class="btn dev-advanced"
      :aria-expanded="advanced ? 'true' : 'false'"
      aria-controls="dev-advanced"
      data-testid="dev-advanced-toggle"
      :disabled="toggling"
      @click="toggleAdvanced"
    >
      {{ advanced ? "收起進階" : sandbox ? "進階（API 金鑰、模擬出貨、webhook 與投遞紀錄）" : "進階（API 金鑰、webhook 與投遞紀錄）" }}
    </button>
    <div v-if="advanced" id="dev-advanced" class="dev-advanced__body">
      <p v-if="optionsError" class="ppage__error" role="alert">{{ optionsError }}</p>
      <ApiKeysPanel :options="options" :sandbox="sandbox" />
      <SandboxSimulatePanel v-if="sandbox" />
      <WebhooksPanel :options="options" :sandbox="sandbox" @changed="deliveriesToken++" />
      <DeliveriesPanel :options="options" :refresh-token="deliveriesToken" />
    </div>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.dev-sandbox {
  font-weight: 600;
}
.dev-docs__link {
  justify-self: start;
}
.dev-advanced {
  justify-self: start;
}
.dev-advanced__body {
  display: grid;
  gap: calc(var(--gap) * 1.25);
}
@media (max-width: 760px) {
  .dev-docs__link,
  .dev-advanced {
    justify-self: stretch;
    text-align: center;
  }
}
</style>
