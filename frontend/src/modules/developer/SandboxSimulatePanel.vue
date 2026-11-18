<script setup lang="ts">
import { computed, ref } from "vue";
import { decodeError } from "../../api/client";

/**
 * 沙盒的「模擬出貨」（只在模擬模式；SP5 Task 12 的 `POST /api/open/v1/sandbox/orders/{id}/simulate
 * {event: "shipped"}`）。這個端點用沙盒金鑰（`erp_test_` 開頭）呼叫，與官網工程師之後的寫法相同：
 * 金鑰只在送出這一次使用，送出前就清空輸入欄，不存在任何地方。成功時顯示後端的訂單狀態（`status_label`）
 * 與模擬的物流單號，官網會收到與正式相同格式的 `order.shipped` 通知。
 */
const SIMULATE = (id: string) => `/api/open/v1/sandbox/orders/${encodeURIComponent(id)}/simulate`;

const key = ref("");
const orderId = ref("");
const busy = ref(false);
const error = ref("");
const result = ref("");
const canSend = computed(() => !busy.value && key.value.trim() !== "" && orderId.value.trim() !== "");

interface Simulated {
  status_label?: string;
  shipments?: { carrier: string | null; tracking_number: string | null }[];
}

async function simulate(): Promise<void> {
  if (!canSend.value) return;
  const secret = key.value.trim();
  const id = orderId.value.trim();
  // 送出前就清空：金鑰不留在畫面上
  key.value = "";
  error.value = "";
  result.value = "";
  busy.value = true;
  try {
    let res: Response;
    try {
      res = await fetch(SIMULATE(id), {
        method: "POST",
        credentials: "omit",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          Authorization: `Bearer ${secret}`,
          "Idempotency-Key": crypto.randomUUID(),
        },
        body: JSON.stringify({ event: "shipped" }),
      });
    } catch {
      error.value = "無法連線到伺服器，請確認網路後再試。";
      return;
    }
    if (!res.ok) {
      error.value = (await decodeError(res)).message;
      return;
    }
    let order: Simulated = {};
    try {
      order = (await res.json()) as Simulated;
    } catch {
      order = {};
    }
    const last = order.shipments?.[order.shipments.length - 1];
    const tracking = last?.tracking_number ? `，物流單號 ${last.tracking_number}` : "";
    result.value = `已模擬出貨：訂單 ${id} 現在是「${order.status_label ?? "已出貨"}」${tracking}。官網會收到 order.shipped 通知。`;
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="ppage__section" data-testid="sandbox-simulate">
    <h2 class="ppage__section-title">模擬出貨</h2>
    <p class="ppage__lead">沙盒沒有真的倉庫：用這裡把官網送進來的測試訂單標成已出貨，確認官網收到出貨通知後的處理。</p>
    <form class="ppage__form sim-form" novalidate autocomplete="off" @submit.prevent="simulate">
      <label class="field">
        <span class="field__label">沙盒金鑰（erp_test_ 開頭，只用這一次，不會儲存）</span>
        <input v-model="key" type="password" maxlength="200" autocomplete="new-password" spellcheck="false" data-testid="sandbox-simulate-key" />
      </label>
      <label class="field">
        <span class="field__label">官網訂單編號</span>
        <input v-model="orderId" type="text" maxlength="100" spellcheck="false" data-testid="sandbox-simulate-order" />
      </label>
      <div class="ppage__actions">
        <button type="submit" class="btn btn--primary" :disabled="!canSend" data-testid="sandbox-simulate-ship">模擬出貨</button>
      </div>
    </form>
    <p v-if="result" class="ppage__ok" role="status" data-testid="sandbox-simulate-result">{{ result }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="sandbox-simulate-error">{{ error }}</p>
  </section>
</template>

<style scoped src="../company/prod.css"></style>
<style scoped>
.sim-form {
  max-width: 560px;
}
</style>
