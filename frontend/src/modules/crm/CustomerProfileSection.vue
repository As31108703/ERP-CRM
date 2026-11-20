<script setup lang="ts">
import { onMounted, ref } from "vue";
import { ApiError, get } from "../../api/client";
import type { TradeProfile } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import PartyBalanceBadge from "./PartyBalanceBadge.vue";
import { erpErrorMessage } from "../shared/production/errors";
import TradeProfileFields from "../shared/production/TradeProfileFields.vue";
import { useErpOptions } from "../shared/production/useErpOptions";
import { emptyProfileForm, profileBody, profileToForm } from "../shared/production/tradeProfile";

/**
 * 客戶的交易資料。舊客戶可能還沒有（404 profile_missing）：顯示空白表單，第一次儲存才建立
 * （此時紀錄版本是 1）。之後的紀錄版本是交易資料自己的 row_version。
 */
const props = defineProps<{ customerId: string; writable: boolean }>();

const store = useWorkspaceStore();
const URL_ = `/api/v1/crm/customers/${encodeURIComponent(props.customerId)}/profile`;
const loaded = ref(false);
const version = ref(1);
const error = ref("");
const saved = ref(false);
const form = ref(emptyProfileForm());
const { options } = useErpOptions();

onMounted(async () => {
  try {
    const p = await get<TradeProfile>(URL_);
    form.value = profileToForm(p);
    version.value = p.row_version;
  } catch (err) {
    if (!(err instanceof ApiError && err.code === "profile_missing")) error.value = erpErrorMessage(err);
  }
  loaded.value = true;
});

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  saved.value = false;
  const body = profileBody(form.value, { banks: true, code: true });
  if (typeof body === "string") {
    error.value = body;
    return;
  }
  const res = await store.run("PATCH", URL_, body, { localError: true, recordVersion: version.value });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  saved.value = true;
  try {
    const p = await get<TradeProfile>(URL_);
    form.value = profileToForm(p);
    version.value = p.row_version;
  } catch {
    // 儲存已成功，重新讀取失敗不影響結果
  }
}
</script>

<template>
  <form v-if="loaded" class="ppage__form" novalidate data-testid="profile-form" @submit.prevent="submit">
    <h3 class="ppage__section-title">交易資料</h3>
    <PartyBalanceBadge party-kind="customer" :party-id="customerId" />
    <TradeProfileFields :form="form" prefix="profile" :terms="options.payment_terms" :disabled="!writable" bank shipping />
    <p v-if="error" class="ppage__error" role="alert" data-testid="profile-error">{{ error }}</p>
    <p v-if="saved" class="ppage__ok" data-testid="profile-saved">已儲存。</p>
    <div v-if="writable" class="ppage__actions">
      <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="profile-save">儲存交易資料</button>
    </div>
  </form>
</template>

<style scoped src="../company/prod.css"></style>
