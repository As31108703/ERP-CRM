<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ApiError } from "../../../api/client";
import type { EinvCredentialStatus } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { erpErrorMessage } from "../../shared/production/errors";
import { EINV_API, taipeiTime } from "./api";

/**
 * 一個環境（測試或正式）的加值中心金鑰。金鑰只顯示「已設定（末四碼 4567）」，輸入欄一律是空的，
 * 重新輸入 HashKey 與 HashIV 才送出（`PUT /credentials/{env}`，不存成未確認的操作）；送出後清空輸入欄。
 * 特店編號不是密鑰，照後端的值帶入。存好之後按「測試連線」，加值中心的錯誤訊息照登（後端已遮蔽金鑰）。
 * 儲存的結果不明（連不到伺服器、伺服器沒有回應）時，金鑰不會留著重送，所以另外請使用者重新輸入一次再儲存。
 */
const props = defineProps<{ env: "test" | "live"; status: EinvCredentialStatus | null; merchantId: string | null; okAt: string | null }>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();

const ENV_TEXT = { test: "測試環境", live: "正式環境" } as const;
const envText = computed(() => ENV_TEXT[props.env]);

const merchant = ref(props.merchantId ?? "");
const hashKey = ref("");
const hashIv = ref("");
const error = ref("");
/** 上一次儲存結果不明：請使用者重新輸入金鑰。 */
const retype = ref(false);
const notice = ref("");
watch(
  () => props.merchantId,
  (value) => {
    merchant.value = value ?? "";
  },
);

const canSave = computed(() => !store.busy && merchant.value.trim() !== "" && hashKey.value.trim() !== "" && hashIv.value.trim() !== "");
const keyText = computed(() => (props.status?.configured ? `已設定（末四碼 ${props.status.last4 ?? "—"}）` : "尚未設定"));

const MSG_SAVE_UNKNOWN = "金鑰沒有確定存好，請重新輸入 HashKey 與 HashIV 再儲存一次。";

function fail(): void {
  error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
}

/** 送出了、但不知道後端有沒有存好：沒有 HTTP 回應（status 0）、不是 API 錯誤，或閘道與伺服器錯誤（5xx）。 */
function outcomeUnknown(err: unknown): boolean {
  if (err === null) return false;
  return !(err instanceof ApiError) || err.status === 0 || err.status >= 500;
}

async function save(): Promise<void> {
  if (!canSave.value) return;
  error.value = "";
  retype.value = false;
  notice.value = "";
  const body = { merchant_id: merchant.value.trim(), hash_key: hashKey.value.trim(), hash_iv: hashIv.value.trim() };
  // 不論成功與否都清掉輸入欄：金鑰不留在畫面上
  hashKey.value = "";
  hashIv.value = "";
  const res = await store.run("PUT", EINV_API.credentials(props.env), body, { localError: true });
  if (res === null) {
    fail();
    retype.value = outcomeUnknown(store.lastError);
    return;
  }
  notice.value = `${envText.value}的金鑰已儲存，請按「測試連線」。`;
  emit("changed");
}

async function test(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  retype.value = false;
  notice.value = "";
  const res = await store.run("POST", EINV_API.testConnection, { environment: props.env }, { localError: true });
  if (res === null) {
    fail();
    return;
  }
  notice.value = `${envText.value}連線成功。`;
  emit("changed");
}
</script>

<template>
  <div class="einv-cred" :data-testid="`credential-${env}`">
    <dl class="einv-dl">
      <dt>特店編號</dt>
      <dd :data-testid="`credential-${env}-merchant`">{{ merchantId || "尚未設定" }}</dd>
      <dt>金鑰</dt>
      <dd :data-testid="`credential-${env}-status`">{{ keyText }}</dd>
      <dt>連線測試</dt>
      <dd :data-testid="`credential-${env}-ok`">{{ okAt ? `成功（${taipeiTime(okAt)}）` : "還沒測試成功" }}</dd>
    </dl>
    <form class="einv-cred__form" novalidate autocomplete="off" @submit.prevent="save">
      <label class="field">
        <span class="field__label">特店編號（MerchantID）</span>
        <input v-model="merchant" type="text" maxlength="20" spellcheck="false" :data-testid="`credential-${env}-merchant-input`" />
      </label>
      <label class="field">
        <span class="field__label">HashKey（重新輸入才會更新）</span>
        <input v-model="hashKey" type="password" maxlength="64" autocomplete="new-password" spellcheck="false" :data-testid="`credential-${env}-key`" />
      </label>
      <label class="field">
        <span class="field__label">HashIV（重新輸入才會更新）</span>
        <input v-model="hashIv" type="password" maxlength="64" autocomplete="new-password" spellcheck="false" :data-testid="`credential-${env}-iv`" />
      </label>
      <div class="ppage__actions">
        <button type="submit" class="btn btn--primary" :disabled="!canSave" :data-testid="`credential-${env}-save`">儲存{{ envText }}金鑰</button>
        <button type="button" class="btn" :disabled="store.busy || !status?.configured" :data-testid="`credential-${env}-test`" @click="test">測試連線</button>
      </div>
    </form>
    <p v-if="notice" class="ppage__ok" role="status" :data-testid="`credential-${env}-notice`">{{ notice }}</p>
    <p v-if="error" class="ppage__error" role="alert" :data-testid="`credential-${env}-error`">{{ error }}</p>
    <p v-if="retype" class="ppage__error" role="alert" :data-testid="`credential-${env}-retype`">{{ MSG_SAVE_UNKNOWN }}</p>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-cred {
  display: grid;
  gap: 10px;
}
.einv-cred__form {
  display: grid;
  gap: 8px;
  max-width: 520px;
}
</style>
