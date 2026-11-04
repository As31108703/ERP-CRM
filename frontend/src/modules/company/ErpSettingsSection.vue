<script setup lang="ts">
import { onMounted, ref } from "vue";
import { get } from "../../api/client";
import type { ErpSettings } from "../../api/types";
import { useWorkspaceStore } from "../../stores/workspace";
import { erpErrorMessage } from "../shared/production/errors";
import { usePermissions } from "./production";

/** 開帳日：從這一天開始記帳。已經有過帳的單據後就不能再改。 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/erp/settings";
const settings = ref<ErpSettings | null>(null);
const date = ref("");
const error = ref("");
const saved = ref(false);

async function load(): Promise<void> {
  try {
    settings.value = await get<ErpSettings>(API);
    date.value = settings.value.opening_date;
  } catch (err) {
    error.value = erpErrorMessage(err);
  }
}
onMounted(load);

async function save(): Promise<void> {
  if (!settings.value || store.busy) return;
  error.value = "";
  saved.value = false;
  if (!/^\d{4}-\d{2}-01$/.test(date.value)) {
    error.value = "開帳日要選某個月的 1 號，例如 2027-01-01。";
    return;
  }
  const res = await store.run("PATCH", API, { opening_date: date.value }, { localError: true, recordVersion: settings.value.row_version });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  saved.value = true;
  await load();
}
</script>

<template>
  <section class="ppage__section" data-testid="erp-settings">
    <h2 class="ppage__section-title">開帳日</h2>
    <p class="ppage__lead">進銷存從這一天開始記帳，更早日期的單據不能建立。</p>
    <form class="ppage__form" novalidate @submit.prevent="save">
      <label class="field">
        <span class="field__label">開帳日</span>
        <input v-model="date" type="date" :disabled="!settings || settings.opening_date_locked || !can('company:manage')" data-testid="opening-date" />
      </label>
      <p v-if="settings?.opening_date_locked" class="ppage__lead" data-testid="opening-date-locked">已經有過帳的單據，開帳日不能再改。</p>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-if="saved" class="ppage__ok">已儲存。</p>
      <div v-if="settings && !settings.opening_date_locked && can('company:manage')" class="ppage__actions">
        <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="opening-date-save">儲存開帳日</button>
      </div>
    </form>
  </section>
</template>

<style scoped src="./prod.css"></style>
