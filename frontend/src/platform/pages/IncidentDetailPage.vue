<script setup lang="ts">
import { computed, nextTick, ref, shallowRef, watch } from "vue";
import { RouterLink } from "vue-router";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import {
  downloadJson,
  errorText,
  get,
  hoursLeftText,
  LAUNCH_API,
  PLATFORM_API,
  write,
  type CompaniesPage,
  type IncidentDetail,
  type NoticeDraft,
  type PlatformCompany,
} from "../platformApi";

/**
 * 事故明細：72 小時倒數、事故內容、狀態與措施的更新、時間線（只能新增）、受影響公司、
 * 給各公司老闆的通知信草稿（由人確認後自行寄出），以及填主管機關表單用的 JSON 匯出。
 * 狀態名稱與選項、錯誤訊息照登後端。
 */
const props = defineProps<{ id: string }>();

const incident = shallowRef<IncidentDetail | null>(null);
const loadError = ref("");
const done = ref("");
const doneEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    incident.value = await get<IncidentDetail>(LAUNCH_API.incident(props.id));
    resetEdit();
  } catch (err) {
    loadError.value = errorText(err);
  }
}

async function announce(text: string): Promise<void> {
  done.value = text;
  await load();
  await nextTick();
  doneEl.value?.focus();
}

const countdown = computed(() => hoursLeftText(incident.value?.hours_left ?? null));

// ── 更新狀態與措施 ──
const edit = ref({ status: "", measures: "", records: "" });
const editBusy = ref(false);
const editError = ref("");

function resetEdit(): void {
  const i = incident.value;
  if (!i) return;
  edit.value = { status: i.status, measures: i.measures, records: i.estimated_records === null ? "" : String(i.estimated_records) };
}

async function saveEdit(): Promise<void> {
  const i = incident.value;
  if (!i || editBusy.value) return;
  editError.value = "";
  const body: Record<string, unknown> = {};
  if (edit.value.status !== i.status) body.status = edit.value.status;
  if (edit.value.measures.trim() !== i.measures) body.measures = edit.value.measures.trim();
  const records = String(edit.value.records).trim();
  const current = i.estimated_records === null ? "" : String(i.estimated_records);
  if (records !== current) {
    if (records && !/^\d+$/.test(records)) {
      editError.value = "估計筆數請填 0 以上的整數。";
      return;
    }
    body.estimated_records = records ? Number(records) : null;
  }
  if (Object.keys(body).length === 0) {
    editError.value = "沒有要更新的內容。";
    return;
  }
  editBusy.value = true;
  try {
    await write("PATCH", LAUNCH_API.incident(i.id), body);
    await announce("已更新事故紀錄。");
  } catch (err) {
    editError.value = errorText(err);
  } finally {
    editBusy.value = false;
  }
}

// ── 時間線 ──
const note = ref("");
const noteBusy = ref(false);
const noteError = ref("");

async function addNote(): Promise<void> {
  const i = incident.value;
  if (!i || noteBusy.value) return;
  noteError.value = "";
  if (!note.value.trim()) {
    noteError.value = "請填處理經過。";
    return;
  }
  noteBusy.value = true;
  try {
    await write("POST", LAUNCH_API.incidentAction(i.id, "events"), { note: note.value.trim() });
    note.value = "";
    await announce("已加到時間線。");
  } catch (err) {
    noteError.value = errorText(err);
  } finally {
    noteBusy.value = false;
  }
}

// ── 受影響公司 ──
const query = ref("");
const found = shallowRef<PlatformCompany[]>([]);
const picked = ref<string[]>([]);
const searching = ref(false);
const companyError = ref("");
const companyBusy = ref(false);
const searched = ref(false);

async function search(): Promise<void> {
  if (searching.value) return;
  companyError.value = "";
  const q = query.value.trim();
  if (!q) {
    companyError.value = "請輸入公司名稱或統一編號。";
    return;
  }
  searching.value = true;
  try {
    const page = await get<CompaniesPage>(PLATFORM_API.companies, { q });
    const known = new Set((incident.value?.companies ?? []).map((c) => c.id));
    found.value = page.items.filter((c) => !known.has(c.id));
    picked.value = [];
    searched.value = true;
  } catch (err) {
    companyError.value = errorText(err);
  } finally {
    searching.value = false;
  }
}

async function addCompanies(): Promise<void> {
  const i = incident.value;
  if (!i || companyBusy.value) return;
  companyError.value = "";
  if (picked.value.length === 0) {
    companyError.value = "請勾選受影響的公司。";
    return;
  }
  companyBusy.value = true;
  try {
    await write("POST", LAUNCH_API.incidentAction(i.id, "companies"), { company_ids: [...picked.value] });
    found.value = [];
    picked.value = [];
    searched.value = false;
    query.value = "";
    drafts.value = [];
    await announce("已加入受影響的公司。");
  } catch (err) {
    companyError.value = errorText(err);
  } finally {
    companyBusy.value = false;
  }
}

// ── 通知信草稿、匯出 ──
const drafts = shallowRef<NoticeDraft[]>([]);
const draftBusy = ref(false);
const draftError = ref("");
const draftsLoaded = ref(false);

async function loadDrafts(): Promise<void> {
  const i = incident.value;
  if (!i || draftBusy.value) return;
  draftBusy.value = true;
  draftError.value = "";
  try {
    drafts.value = (await get<{ drafts: NoticeDraft[] }>(LAUNCH_API.incidentAction(i.id, "notice-drafts"))).drafts;
    draftsLoaded.value = true;
  } catch (err) {
    draftError.value = errorText(err);
  } finally {
    draftBusy.value = false;
  }
}

const exportBusy = ref(false);
const exportError = ref("");

async function exportRecord(): Promise<void> {
  const i = incident.value;
  if (!i || exportBusy.value) return;
  exportBusy.value = true;
  exportError.value = "";
  try {
    const data = await get<unknown>(LAUNCH_API.incidentAction(i.id, "export"));
    downloadJson(data, `incident-${i.id}.json`);
  } catch (err) {
    exportError.value = errorText(err);
  } finally {
    exportBusy.value = false;
  }
}

watch(
  () => props.id,
  () => {
    drafts.value = [];
    draftsLoaded.value = false;
    done.value = "";
    void load();
  },
  { immediate: true },
);
</script>

<template>
  <div class="pf-page" data-testid="platform-incident">
    <PageHead code="PLATFORM · INCIDENT" :title="incident ? `事故 #${incident.id}` : '事故'" lead="72 小時內通報；我們是受託者，通知各公司的老闆，由公司決定是否通知當事人。" />
    <p><RouterLink :to="{ name: 'incidents' }">回到事故清單</RouterLink></p>
    <p v-if="loadError" class="pf-error" role="alert" data-testid="incident-error">{{ loadError }}</p>
    <div ref="doneEl" tabindex="-1" class="pf-result">
      <p v-if="done" class="pf-ok" role="status" data-testid="incident-done">{{ done }}</p>
    </div>

    <template v-if="incident">
      <section class="pf-section" aria-labelledby="inc-facts">
        <div class="pf-section__head">
          <h2 id="inc-facts" class="pf-section__title">事故內容</h2>
          <span class="badge" data-testid="incident-status">{{ incident.status_label }}</span>
        </div>
        <p v-if="countdown" class="pf-countdown" :class="{ 'pf-countdown--over': countdown.overdue }" data-testid="incident-countdown">
          72 小時通報期限 {{ formatDateTime(incident.deadline_at) }}，{{ countdown.text }}
        </p>
        <dl class="pf-dl">
          <dt>發現時間</dt>
          <dd>{{ formatDateTime(incident.detected_at) }}</dd>
          <dt>知悉時間</dt>
          <dd>{{ formatDateTime(incident.aware_at) }}</dd>
          <dt>發現方式與經過</dt>
          <dd class="pf-pre">{{ incident.discovery }}</dd>
          <dt>資料類別</dt>
          <dd>{{ incident.data_categories.length ? incident.data_categories.join("、") : "尚待確認" }}</dd>
          <dt>估計筆數</dt>
          <dd>{{ incident.estimated_records === null ? "尚待確認" : `約 ${incident.estimated_records} 筆` }}</dd>
          <dt>因應措施</dt>
          <dd class="pf-pre">{{ incident.measures || "尚未填寫" }}</dd>
        </dl>
        <form class="pf-form" novalidate data-testid="incident-edit" @submit.prevent="saveEdit">
          <label class="field">
            <span class="field__label">狀態</span>
            <select v-model="edit.status" data-testid="incident-edit-status">
              <option v-for="o in incident.status_options" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">估計筆數</span>
            <input v-model="edit.records" type="text" inputmode="numeric" data-testid="incident-edit-records" />
          </label>
          <label class="field">
            <span class="field__label">已採取的因應措施</span>
            <textarea v-model="edit.measures" rows="3" maxlength="5000" data-testid="incident-edit-measures" />
          </label>
          <p v-if="editError" class="pf-error" role="alert" data-testid="incident-edit-error">{{ editError }}</p>
          <div class="pf-actions">
            <button type="submit" class="btn btn--primary" :disabled="editBusy" data-testid="incident-edit-save">{{ editBusy ? "處理中…" : "更新" }}</button>
          </div>
        </form>
      </section>

      <section class="pf-section" aria-labelledby="inc-timeline">
        <h2 id="inc-timeline" class="pf-section__title">時間線</h2>
        <ol class="pf-timeline" data-testid="incident-timeline">
          <li v-for="(e, idx) in incident.events" :key="idx" data-testid="incident-event">
            <span class="pf-timeline__at">{{ formatDateTime(e.at) }}<template v-if="e.by">・{{ e.by }}</template></span>
            <span class="pf-pre">{{ e.note }}</span>
          </li>
        </ol>
        <form class="pf-form" novalidate data-testid="incident-note-form" @submit.prevent="addNote">
          <label class="field">
            <span class="field__label">新增處理經過</span>
            <textarea v-model="note" rows="2" maxlength="2000" data-testid="incident-note" />
          </label>
          <p v-if="noteError" class="pf-error" role="alert" data-testid="incident-note-error">{{ noteError }}</p>
          <div class="pf-actions">
            <button type="submit" class="btn" :disabled="noteBusy" data-testid="incident-note-submit">{{ noteBusy ? "處理中…" : "加到時間線" }}</button>
          </div>
        </form>
      </section>

      <section class="pf-section" aria-labelledby="inc-companies">
        <h2 id="inc-companies" class="pf-section__title">受影響公司（{{ incident.companies.length }}）</h2>
        <ul v-if="incident.companies.length" class="pf-plain" data-testid="incident-companies">
          <li v-for="c in incident.companies" :key="c.id">
            <RouterLink :to="{ name: 'company', params: { id: c.id } }">{{ c.name }}</RouterLink>
            <span class="num">（{{ c.tax_id }}）</span>
          </li>
        </ul>
        <form class="pf-form" novalidate data-testid="incident-company-search" @submit.prevent="search">
          <label class="field">
            <span class="field__label">找公司（名稱或統一編號）</span>
            <input v-model="query" type="search" data-testid="incident-company-q" />
          </label>
          <div class="pf-actions">
            <button type="submit" class="btn" :disabled="searching" data-testid="incident-company-find">{{ searching ? "搜尋中…" : "搜尋" }}</button>
          </div>
        </form>
        <fieldset v-if="found.length" class="pf-checks">
          <legend>勾選受影響的公司</legend>
          <label v-for="c in found" :key="c.id" class="pf-check">
            <input v-model="picked" type="checkbox" :value="c.id" :data-testid="`incident-pick-${c.id}`" />
            {{ c.name }}（{{ c.tax_id }}）
          </label>
        </fieldset>
        <p v-else-if="searched" class="pf-empty">沒有符合、而且還沒加入的公司。</p>
        <p v-if="companyError" class="pf-error" role="alert" data-testid="incident-company-error">{{ companyError }}</p>
        <div v-if="found.length" class="pf-actions">
          <button type="button" class="btn btn--primary" :disabled="companyBusy" data-testid="incident-company-add" @click="addCompanies">
            {{ companyBusy ? "處理中…" : "加入受影響公司" }}
          </button>
        </div>
      </section>

      <section class="pf-section" aria-labelledby="inc-drafts">
        <h2 id="inc-drafts" class="pf-section__title">通知信草稿與匯出</h2>
        <p class="pf-lead">每家受影響公司一封給老闆的通知信草稿，請確認內容後自行寄出。匯出是填主管機關表單用的事故紀錄（沒有公司的業務資料）。</p>
        <div class="pf-actions">
          <button type="button" class="btn" :disabled="draftBusy" data-testid="incident-drafts" @click="loadDrafts">{{ draftBusy ? "產生中…" : "產生通知信草稿" }}</button>
          <button type="button" class="btn" :disabled="exportBusy" data-testid="incident-export" @click="exportRecord">{{ exportBusy ? "匯出中…" : "匯出事故紀錄（JSON）" }}</button>
        </div>
        <p v-if="draftError" class="pf-error" role="alert" data-testid="incident-drafts-error">{{ draftError }}</p>
        <p v-if="exportError" class="pf-error" role="alert" data-testid="incident-export-error">{{ exportError }}</p>
        <p v-if="draftsLoaded && drafts.length === 0" class="pf-empty">還沒有加入受影響的公司。</p>
        <article v-for="d in drafts" :key="d.company_id" class="pf-draft" data-testid="incident-draft">
          <h3 class="pf-draft__title">{{ d.company_name }}</h3>
          <p class="pf-lead">收件人：{{ d.to.length ? d.to.join("、") : "（這家公司沒有老闆的 email）" }}</p>
          <p class="pf-lead">主旨：{{ d.subject }}</p>
          <label class="field">
            <span class="field__label">內容</span>
            <textarea :value="d.body" rows="12" readonly data-testid="incident-draft-body" />
          </label>
        </article>
      </section>
    </template>
  </div>
</template>

<style scoped>
.pf-result {
  display: grid;
  gap: 8px;
  outline: none;
}
.pf-result:empty {
  display: none;
}
</style>
