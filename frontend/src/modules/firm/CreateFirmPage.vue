<script setup lang="ts">
import { ref } from "vue";
import { useRouter } from "vue-router";
import { accountPost } from "../../api/client";
import { authErrorMessage } from "../../lib/authErrors";
import { useAuthStore } from "../../stores/auth";
import { FIRM_API } from "../company/production";
import PageHead from "../shared/PageHead.vue";

/** 建立記帳事務所：建立者是事務所負責人，之後可以邀請同仁、寄委任邀請給客戶公司。 */
const auth = useAuthStore();
const router = useRouter();

const name = ref("");
const taxId = ref("");
const busy = ref(false);
const error = ref("");

async function submit(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  if (!name.value.trim()) {
    error.value = "請填寫「事務所名稱」。";
    return;
  }
  busy.value = true;
  try {
    const body: Record<string, string> = { name: name.value.trim() };
    if (taxId.value.trim()) body.tax_id = taxId.value.trim();
    const res = await accountPost<{ firm: { id: string } }>(FIRM_API.root, body);
    await auth.me().catch(() => null);
    await router.replace(`/firm/${res.firm.id}`);
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-firm-create">
    <PageHead code="FIRM · NEW" title="建立記帳事務所" lead="建立之後，你可以邀請同仁加入，也可以寄委任邀請給客戶公司的老闆。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate data-testid="firm-create-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">事務所名稱</span>
          <input v-model="name" type="text" maxlength="100" autocomplete="organization" data-testid="firm-name" />
        </label>
        <label class="field">
          <span class="field__label">統一編號（選填）</span>
          <input v-model="taxId" type="text" inputmode="numeric" maxlength="8" class="num" data-testid="firm-tax-id" />
          <span class="field__hint">只用來顯示，讓客戶認得你。</span>
        </label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="firm-create-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="busy">{{ busy ? "建立中…" : "建立事務所" }}</button>
        </div>
      </form>
    </section>
  </div>
</template>

<style scoped src="../company/prod.css"></style>
