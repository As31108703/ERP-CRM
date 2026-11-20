<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { RouterLink, useRouter } from "vue-router";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import { errorText, get, hoursLeftText, LAUNCH_API, localInputToIso, write, type IncidentRow } from "../platformApi";

/**
 * 個資事故（`incidents.manage`：管理員；流程見 deploy/runbooks/privacy-incident.md）：事故清單（新的在前）、
 * 72 小時通報期限的倒數（後端算好的 `hours_left`）、狀態（後端的名稱）與受影響公司家數。
 * 「新增事故」記下發現時間、知悉時間與發現方式，建立後進入明細補充受影響公司、時間線與通知信草稿。
 */
const router = useRouter();
const items = shallowRef<IncidentRow[]>([]);
const loading = ref(false);
const loadError = ref("");

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    items.value = (await get<{ items: IncidentRow[] }>(LAUNCH_API.incidents)).items;
  } catch (err) {
    loadError.value = errorText(err);
  } finally {
    loading.value = false;
  }
}
onMounted(load);

// ── 新增 ──
const formId = "pf-incident-new";
const creating = ref(false);
const busy = ref(false);
const error = ref("");
const form = ref({ detected: "", aware: "", discovery: "", categories: "", records: "", measures: "" });

function openCreate(): void {
  form.value = { detected: "", aware: "", discovery: "", categories: "", records: "", measures: "" };
  error.value = "";
  creating.value = true;
}

function close(): void {
  if (!busy.value) creating.value = false;
}

async function submit(): Promise<void> {
  if (busy.value) return;
  error.value = "";
  const f = form.value;
  const detected = localInputToIso(f.detected);
  const aware = localInputToIso(f.aware);
  if (!detected || !aware || !f.discovery.trim()) {
    error.value = "請填發現時間、知悉時間與發現方式。";
    return;
  }
  const records = String(f.records).trim();
  if (records && !/^\d+$/.test(records)) {
    error.value = "估計筆數請填 0 以上的整數。";
    return;
  }
  const body: Record<string, unknown> = {
    detected_at: detected,
    aware_at: aware,
    discovery: f.discovery.trim(),
    data_categories: f.categories
      .split(/[,，、\n]/)
      .map((c) => c.trim())
      .filter(Boolean),
    measures: f.measures.trim(),
  };
  if (records) body.estimated_records = Number(records);
  busy.value = true;
  try {
    const res = await write<{ incident_id: number }>("POST", LAUNCH_API.incidents, body);
    creating.value = false;
    await router.push({ name: "incident", params: { id: String(res.result.incident_id) } });
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-incidents">
    <PageHead code="PLATFORM · INCIDENTS" title="個資事故" lead="記錄事故、追蹤 72 小時通報期限、通知受影響的公司。" />
    <div class="pf-actions">
      <button type="button" class="btn btn--primary" data-testid="incidents-new" @click="openCreate">新增事故</button>
    </div>
    <p v-if="loadError" class="pf-error" role="alert" data-testid="incidents-error">{{ loadError }}</p>
    <section class="pf-section">
      <p v-if="!loading && !loadError && items.length === 0" class="pf-empty" data-testid="incidents-empty">目前沒有事故紀錄。</p>
      <table v-else-if="items.length" class="pf-table" data-testid="incidents-table">
        <caption class="sr-only">事故清單</caption>
        <thead>
          <tr>
            <th scope="col">事故</th>
            <th scope="col">狀態</th>
            <th scope="col">知悉時間</th>
            <th scope="col">72 小時期限</th>
            <th scope="col">受影響公司</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="i in items" :key="i.id" :data-testid="`incident-row-${i.id}`">
            <td data-label="事故">
              <RouterLink :to="{ name: 'incident', params: { id: String(i.id) } }" :data-testid="`incident-link-${i.id}`">
                #{{ i.id }} {{ i.discovery.length > 40 ? `${i.discovery.slice(0, 40)}…` : i.discovery }}
              </RouterLink>
            </td>
            <td data-label="狀態">{{ i.status_label }}</td>
            <td data-label="知悉時間">{{ formatDateTime(i.aware_at) }}</td>
            <td data-label="72 小時期限">
              <span>{{ formatDateTime(i.deadline_at) }}</span>
              <strong
                v-if="hoursLeftText(i.hours_left)"
                class="pf-countdown"
                :class="{ 'pf-countdown--over': hoursLeftText(i.hours_left)?.overdue }"
                :data-testid="`incident-hours-${i.id}`"
              >
                {{ hoursLeftText(i.hours_left)?.text }}
              </strong>
            </td>
            <td data-label="受影響公司">{{ i.companies }} 家</td>
          </tr>
        </tbody>
      </table>
    </section>

    <Dialog :open="creating" title="新增事故" wide @close="close">
      <form :id="formId" class="pf-form" novalidate data-testid="incident-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">發現時間</span>
          <input v-model="form.detected" type="datetime-local" required data-testid="incident-detected" />
        </label>
        <label class="field">
          <span class="field__label">知悉時間</span>
          <input v-model="form.aware" type="datetime-local" required data-testid="incident-aware" />
          <span class="field__hint">72 小時通報期限從知悉時間起算。</span>
        </label>
        <label class="field">
          <span class="field__label">發現方式與事故經過</span>
          <textarea v-model="form.discovery" rows="4" maxlength="5000" required data-testid="incident-discovery" />
        </label>
        <label class="field">
          <span class="field__label">涉及的資料類別（選填）</span>
          <input v-model="form.categories" type="text" data-testid="incident-categories" />
          <span class="field__hint">以頓號或逗號分隔，例如：姓名、email、電話。</span>
        </label>
        <label class="field">
          <span class="field__label">估計筆數（選填）</span>
          <input v-model="form.records" type="text" inputmode="numeric" data-testid="incident-records" />
        </label>
        <label class="field">
          <span class="field__label">已採取的因應措施（選填）</span>
          <textarea v-model="form.measures" rows="3" maxlength="5000" data-testid="incident-measures" />
        </label>
        <p v-if="error" class="pf-error" role="alert" data-testid="incident-form-error">{{ error }}</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="close">取消</button>
        <button type="submit" class="btn btn--primary" :form="formId" :disabled="busy" data-testid="incident-submit">
          {{ busy ? "處理中…" : "建立事故紀錄" }}
        </button>
      </template>
    </Dialog>
  </div>
</template>
