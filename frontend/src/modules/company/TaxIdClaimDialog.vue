<script setup lang="ts">
import { ref, watch } from "vue";
import { accountPost, ApiError } from "../../api/client";
import type { TaxIdClaimReceived } from "../../api/types";
import Dialog from "../../ui/Dialog.vue";
import { COMPANY_API } from "./production";

/**
 * 統一編號申請（雲端版；`POST /api/v1/company/tax-id-claims {tax_id, note?}`，回 202）：統一編號被別人先
 * 建立了公司時，真正的公司提出申請，由平台人工核對公司登記資料後釋出。結果與錯誤訊息照登後端
 * （例如「已收到申請…」、已經申請過、這個統一編號目前沒有公司使用、每天的次數上限）。
 */
const props = defineProps<{ open: boolean; taxId: string }>();
const emit = defineEmits<{ close: [] }>();

const NOTE_MAX = 500;
const formId = "tax-id-claim-form";
const tax = ref("");
const note = ref("");
const busy = ref(false);
const error = ref("");
const received = ref("");

watch(
  () => props.open,
  (open) => {
    if (!open) return;
    tax.value = props.taxId;
    note.value = "";
    error.value = "";
    received.value = "";
  },
  { immediate: true },
);

async function submit(): Promise<void> {
  if (busy.value || received.value) return;
  error.value = "";
  const value = tax.value.trim();
  if (!/^\d{8}$/.test(value)) {
    error.value = "請輸入 8 位數字的統一編號。";
    return;
  }
  busy.value = true;
  try {
    const body: Record<string, string> = { tax_id: value };
    if (note.value.trim()) body.note = note.value.trim();
    const res = await accountPost<TaxIdClaimReceived>(COMPANY_API.taxIdClaims, body);
    received.value = res.message;
  } catch (err) {
    error.value = err instanceof ApiError ? err.message : "送出失敗，請再試一次。";
  } finally {
    busy.value = false;
  }
}

function close(): void {
  if (!busy.value) emit("close");
}
</script>

<template>
  <Dialog :open="open" title="提出統一編號申請" @close="close">
    <p v-if="received" class="ppage__ok" role="status" data-testid="tax-id-claim-received">{{ received }}</p>
    <form v-else :id="formId" class="ppage__form" novalidate data-testid="tax-id-claim-form" @submit.prevent="submit">
      <p class="ppage__meta">我們會核對公司登記資料（例如請你提供登記文件），確認後釋出這個統一編號，你就能用它建立公司。原本那家公司會暫停使用。</p>
      <label class="field">
        <span class="field__label">統一編號</span>
        <input v-model="tax" type="text" inputmode="numeric" maxlength="8" required class="num" data-testid="tax-id-claim-tax" />
      </label>
      <label class="field">
        <span class="field__label">說明（選填）</span>
        <textarea v-model="note" rows="3" :maxlength="NOTE_MAX" data-testid="tax-id-claim-note" />
        <span class="field__hint">例如公司登記的負責人姓名、方便聯絡的時間，{{ NOTE_MAX }} 字以內。</span>
      </label>
      <p v-if="error" class="ppage__error" role="alert" data-testid="tax-id-claim-error">{{ error }}</p>
    </form>
    <template #footer>
      <button type="button" class="btn btn--ghost" :disabled="busy" data-testid="tax-id-claim-close" @click="close">{{ received ? "關閉" : "取消" }}</button>
      <button v-if="!received" type="submit" class="btn btn--primary" :form="formId" :disabled="busy" data-testid="tax-id-claim-submit">
        {{ busy ? "送出中…" : "送出申請" }}
      </button>
    </template>
  </Dialog>
</template>

<style scoped src="./prod.css"></style>
