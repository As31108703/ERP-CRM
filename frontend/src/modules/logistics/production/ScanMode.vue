<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { LOG_API, playOk } from "./logisticsApi";

/**
 * 刷單號（`POST /api/v1/logistics/scan {order_barcode, tracking_barcode, carrier}`，`logistics:write`）：
 * 先刷訂單或出貨單條碼（Enter 跳到下一格），再刷託運單條碼（Enter 送出）。成功時綠色閃示、播放提示音
 * （瀏覽器不允許時靜默）、清空並回到第一格；失敗時大字顯示後端的訊息（例如「這張託運單號已經用在訂單
 * A123」），輸入保留，焦點回到託運單號那一格方便重刷。上一張還在送出時又按 Enter：顯示「處理中…」並記下，
 * 上一張成功後如果兩格已經刷好新的條碼就接著送出（失敗時不自動重送）。手機 390px 寬也不需要左右捲動。
 */
const props = defineProps<{ carrier: string; carrierLabel: string }>();
const emit = defineEmits<{ attached: []; close: [] }>();
const store = useWorkspaceStore();

const orderCode = ref("");
const trackingCode = ref("");
const first = ref<HTMLInputElement | null>(null);
const second = ref<HTMLInputElement | null>(null);
const error = ref("");
const ok = ref("");
const flash = ref(false);
/** 送出中又按了 Enter（掃描器很快）：完成後再處理一次。 */
const queued = ref(false);
let flashTimer: ReturnType<typeof setTimeout> | null = null;
const FLASH_MS = 900;

function next(): void {
  if (!orderCode.value.trim()) return;
  second.value?.focus();
}

async function submit(): Promise<void> {
  if (store.busy) {
    queued.value = true;
    return;
  }
  const order = orderCode.value.trim();
  const tracking = trackingCode.value.trim();
  if (!order) {
    first.value?.focus();
    return;
  }
  if (!tracking) {
    second.value?.focus();
    return;
  }
  error.value = "";
  ok.value = "";
  const res = await store.run("POST", LOG_API.scan, { order_barcode: order, tracking_barcode: tracking, carrier: props.carrier }, { localError: true });
  const again = queued.value;
  queued.value = false;
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    await nextTick();
    second.value?.select();
    second.value?.focus();
    return;
  }
  ok.value = `已帶回：${order} → ${tracking}`;
  // 送出期間已經刷了新的條碼（不是剛剛送出的那一組）：保留，按過 Enter 的話接著送
  const fresh = orderCode.value.trim() !== order || trackingCode.value.trim() !== tracking;
  if (!fresh) {
    orderCode.value = "";
    trackingCode.value = "";
  }
  flash.value = true;
  if (flashTimer) clearTimeout(flashTimer);
  flashTimer = setTimeout(() => (flash.value = false), FLASH_MS);
  playOk();
  emit("attached");
  await nextTick();
  if (fresh && again && orderCode.value.trim() && trackingCode.value.trim()) {
    void submit();
    return;
  }
  first.value?.focus();
}

onMounted(() => first.value?.focus());
onBeforeUnmount(() => {
  if (flashTimer) clearTimeout(flashTimer);
});
</script>

<template>
  <section class="scan" :class="{ 'scan--ok': flash }" data-testid="scan-mode" aria-label="刷單號">
    <header class="scan__head">
      <h3 class="scan__title">刷單號・{{ carrierLabel }}</h3>
      <button type="button" class="btn btn--sm" data-testid="scan-close" @click="emit('close')">結束刷單號</button>
    </header>
    <form class="scan__form" novalidate @submit.prevent="submit">
      <label class="scan__field">
        <span class="scan__label">1. 訂單或出貨單條碼</span>
        <input
          ref="first"
          v-model="orderCode"
          class="scan__input"
          type="text"
          inputmode="text"
          autocomplete="off"
          autocapitalize="characters"
          spellcheck="false"
          maxlength="100"
          data-testid="scan-order"
          @keydown.enter.prevent="next"
        />
      </label>
      <label class="scan__field">
        <span class="scan__label">2. 託運單條碼</span>
        <input
          ref="second"
          v-model="trackingCode"
          class="scan__input"
          type="text"
          inputmode="text"
          autocomplete="off"
          autocapitalize="characters"
          spellcheck="false"
          maxlength="100"
          data-testid="scan-tracking"
          @keydown.enter.prevent="submit"
        />
      </label>
      <button type="submit" class="btn btn--primary scan__submit" :disabled="store.busy" data-testid="scan-submit">送出</button>
    </form>
    <p v-if="queued" class="scan__ok" role="status" data-testid="scan-busy">處理中…上一張送完會接著送出</p>
    <p v-if="error" class="scan__error" role="alert" data-testid="scan-error">{{ error }}</p>
    <p v-else-if="ok" class="scan__ok" role="status" data-testid="scan-ok">{{ ok }}</p>
  </section>
</template>

<style scoped>
.scan {
  display: grid;
  gap: 12px;
  padding: 12px;
  border: 2px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
  max-width: 100%;
  box-sizing: border-box;
  transition: background-color 0.2s, border-color 0.2s;
}
.scan--ok {
  border-color: var(--ok, #2e7d32);
  background: color-mix(in srgb, var(--ok, #2e7d32) 18%, transparent);
}
.scan__head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}
.scan__title {
  margin: 0;
  font-size: 1.05rem;
  overflow-wrap: anywhere;
}
.scan__form {
  display: grid;
  gap: 12px;
  min-width: 0;
}
.scan__field {
  display: grid;
  gap: 4px;
  min-width: 0;
}
.scan__label {
  font-weight: 600;
}
.scan__input {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
  font-size: 1.6rem;
  padding: 10px 12px;
  font-family: var(--mono, monospace);
  letter-spacing: 0.04em;
}
.scan__submit {
  width: 100%;
  font-size: 1.1rem;
  padding: 10px;
}
.scan__error {
  margin: 0;
  font-size: 1.5rem;
  font-weight: 700;
  line-height: 1.35;
  color: var(--danger);
  overflow-wrap: anywhere;
}
.scan__ok {
  margin: 0;
  font-size: 1.2rem;
  font-weight: 600;
  color: var(--ok, #2e7d32);
  overflow-wrap: anywhere;
}
</style>
