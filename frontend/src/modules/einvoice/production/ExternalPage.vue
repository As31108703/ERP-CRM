<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvReminder } from "../../../api/types";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import ImportWizard, { type Batch } from "../../shared/production/ImportWizard.vue";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { fetchReminders, INVOICES_PATH } from "./api";
import ExternalRegisterForm from "./ExternalRegisterForm.vue";
import PlatformReminders from "./PlatformReminders.vue";
import "./einvoice.css";

/**
 * 外部發票（§5.7）：不是本系統開的發票也要算進營業稅。三種登錄方式：
 * 檔案匯入（共用的匯入精靈，種類 `einvoice_external`）、單張登錄，以及平台開立提醒（到平台加值中心開完後登錄號碼）。
 * 登錄表單的選項在這頁讀一次，傳給兩張表單；提醒第一次讀到之前顯示「讀取中…」，不先說「沒有」。
 */
const { options } = useErpOptions();
const reminders = ref<EinvReminder[]>([]);
const remindersLoaded = ref(false);
const reminderError = ref("");
const chosen = ref<EinvReminder | null>(null);
const notice = ref("");
const result = ref<Batch | null>(null);
const wizardKey = ref(0);

const imported = computed(() => {
  const r = result.value?.result as { registered?: number; skipped?: number } | null | undefined;
  return { registered: r?.registered ?? 0, skipped: r?.skipped ?? 0 };
});

async function loadReminders(): Promise<void> {
  reminderError.value = "";
  try {
    reminders.value = await fetchReminders();
  } catch (err) {
    reminderError.value = erpErrorMessage(err);
  } finally {
    remindersLoaded.value = true;
  }
}

function pick(r: EinvReminder): void {
  notice.value = "";
  chosen.value = r;
}

async function registered(message: string): Promise<void> {
  notice.value = message;
  chosen.value = null;
  await loadReminders();
}

function again(): void {
  result.value = null;
  wizardKey.value += 1;
}

onMounted(() => void loadReminders());
</script>

<template>
  <div class="ppage" data-testid="page-einv-external">
    <PageHead code="EIV" title="外部發票" lead="不是這個系統開的發票（收銀機、手開、在平台加值中心開的）也要報營業稅。在這裡登錄，營業稅會一起算。">
      <RouterLink :to="INVOICES_PATH" class="btn">回發票清單</RouterLink>
    </PageHead>

    <section class="ppage__section" data-testid="external-reminders">
      <h2 class="ppage__section-title">要到平台開立的發票</h2>
      <PlatformReminders :items="reminders" :error="reminderError" :loaded="remindersLoaded" @register="pick" />
      <div v-if="chosen" class="einv-ext-chosen" data-testid="external-reminder-form">
        <h3 class="ppage__section-title">登錄平台開立的發票</h3>
        <ExternalRegisterForm :options="options" :reminder="chosen" testid="reminder-ext" @done="registered" @cancel="chosen = null" />
      </div>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">單張登錄</h2>
      <p class="ppage__meta">登錄一張不是這個系統開的發票（其他加值中心的電子發票、手開或收銀機發票）。很多張時用下面的檔案匯入比較快。</p>
      <ExternalRegisterForm :options="options" @done="registered" />
    </section>

    <p v-if="notice" class="ppage__ok" role="status" data-testid="external-notice">{{ notice }}</p>

    <section class="ppage__section" data-testid="external-import">
      <h2 class="ppage__section-title">檔案匯入</h2>
      <template v-if="!result">
        <p class="ppage__meta">一列一張發票。第一次匯入時指定每一欄是什麼，之後同樣格式的檔案就不用再指定。</p>
        <ImportWizard :key="wizardKey" kind="einvoice_external" :params="{}" @done="result = $event" />
      </template>
      <div v-else data-testid="external-import-result">
        <p>已登錄 {{ imported.registered }} 張，略過 {{ imported.skipped }} 張（之前已經登錄過）。</p>
        <p v-for="n in result.notices ?? []" :key="n" class="ppage__meta">{{ n }}</p>
        <button type="button" class="btn" data-testid="external-import-again" @click="again">再匯入另一份</button>
      </div>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-ext-chosen {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px dashed var(--line);
}
</style>
