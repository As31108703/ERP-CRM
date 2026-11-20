<script setup lang="ts">
import { computed, ref, watch } from "vue";
import Dialog from "../../ui/Dialog.vue";
import { errorText, reauth, reauthRequest } from "../platformApi";

/**
 * 敏感操作的重新驗證（後端回 401 `platform_reauth_required`）：輸入驗證器上的 6 位數字，
 * 通過後由 `platformApi.write` 以同一份內容重送原本的請求一次；取消則原本的操作不送出。
 * 說明照登後端的訊息；驗證碼錯誤（`totp_invalid`）時照登後端的訊息並可再輸入一次。
 */
const open = computed(() => reauthRequest.value !== null);
const code = ref("");
const busy = ref(false);
const error = ref("");
const formId = "pf-reauth-form";

watch(open, (now) => {
  if (now) {
    code.value = "";
    error.value = "";
  }
});

async function submit(): Promise<void> {
  const req = reauthRequest.value;
  if (!req || busy.value) return;
  const totp = code.value.trim();
  if (!/^\d{6}$/.test(totp)) {
    error.value = "請輸入驗證器上的 6 位數字。";
    return;
  }
  busy.value = true;
  error.value = "";
  try {
    await reauth(totp);
    code.value = "";
    req.resolve(true);
  } catch (err) {
    error.value = errorText(err);
    code.value = "";
  } finally {
    busy.value = false;
  }
}

function cancel(): void {
  reauthRequest.value?.resolve(false);
}
</script>

<template>
  <Dialog :open="open" title="再次輸入驗證碼" @close="cancel">
    <form :id="formId" class="pf-form" novalidate data-testid="reauth-dialog" @submit.prevent="submit">
      <p class="pf-lead" data-testid="reauth-message">{{ reauthRequest?.message }}</p>
      <label class="field">
        <span class="field__label">兩步驟驗證碼</span>
        <input
          v-model="code"
          type="text"
          inputmode="numeric"
          autocomplete="one-time-code"
          maxlength="6"
          required
          :aria-invalid="error ? 'true' : undefined"
          data-testid="reauth-code"
        />
        <span class="field__hint">請輸入驗證器上目前的 6 位數字；剛用過的那一組不能再用，請等下一組。</span>
      </label>
      <p v-if="error" class="pf-error" role="alert" data-testid="reauth-error">{{ error }}</p>
    </form>
    <template #footer>
      <button type="button" class="btn btn--ghost" @click="cancel">取消</button>
      <button type="submit" class="btn btn--primary" :form="formId" :disabled="busy" data-testid="reauth-submit">
        {{ busy ? "確認中…" : "確認" }}
      </button>
    </template>
  </Dialog>
</template>
