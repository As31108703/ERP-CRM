<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { get } from "../../api/client";
import type { CompanyInfo, TemplatesResponse } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import ErpSettingsSection from "./ErpSettingsSection.vue";
import ModulesSection from "./ModulesSection.vue";
import { COMPANY_FIELDS, fieldOf } from "./fields";
import { COMPANY_API, usePermissions } from "./production";

/** 公司資料：名稱與產業可由老闆修改；統一編號建立後不能改（一個統一編號就是一家公司）。 */
const store = useWorkspaceStore();
const auth = useAuthStore();
const { can } = usePermissions();

type CompanyDetail = CompanyInfo & { modules: string[]; created_at: string };

const company = ref<CompanyDetail | null>(null);
const templates = ref<TemplatesResponse["items"]>([]);
const loadError = ref("");
const editing = ref(false);
const name = ref("");
const industry = ref("");
const error = ref("");

const nameField = fieldOf(COMPANY_FIELDS, "name");
const taxField = fieldOf(COMPANY_FIELDS, "tax_id");
const industryField = fieldOf(COMPANY_FIELDS, "industry");
const industryName = computed(() => templates.value.find((t) => t.id === company.value?.industry)?.name ?? company.value?.industry ?? "");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const [c, t] = await Promise.all([get<{ company: CompanyDetail }>(COMPANY_API.company), get<TemplatesResponse>(COMPANY_API.templates).catch(() => null)]);
    company.value = c.company;
    templates.value = t?.items ?? [];
  } catch (err) {
    loadError.value = authErrorMessage(err);
  }
}
onMounted(load);

function startEdit(): void {
  if (!company.value) return;
  name.value = company.value.name;
  industry.value = company.value.industry;
  error.value = "";
  editing.value = true;
}

async function save(): Promise<void> {
  if (!company.value) return;
  const body: Record<string, string> = {};
  if (name.value.trim() !== company.value.name) body.name = name.value.trim();
  if (industry.value !== company.value.industry) body.industry = industry.value;
  if (Object.keys(body).length === 0) {
    editing.value = false;
    return;
  }
  const res = await store.run("PATCH", COMPANY_API.company, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? authErrorMessage(store.lastError) : store.error;
    return;
  }
  editing.value = false;
  await load();
  // 頂列的公司名稱來自公司清單
  await auth.me().catch(() => null);
}
</script>

<template>
  <div class="ppage" data-testid="page-company-profile">
    <PageHead code="COMPANY" title="公司資料" lead="這家公司的基本資料。" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <section v-if="company" class="ppage__section">
      <form v-if="editing" class="ppage__form" novalidate @submit.prevent="save">
        <label class="field">
          <span class="field__label">{{ nameField.label }}</span>
          <input v-model="name" type="text" :maxlength="nameField.maxlength" required data-testid="profile-name" />
        </label>
        <label class="field">
          <span class="field__label">{{ industryField.label }}</span>
          <select v-model="industry" data-testid="profile-industry">
            <option v-for="t in templates" :key="t.id" :value="t.id">{{ t.name }}</option>
          </select>
          <span class="field__hint">只改產業的標示，已經啟用的功能不會變。</span>
        </label>
        <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="editing = false">取消</button>
        </div>
      </form>
      <dl v-else class="profile">
        <div>
          <dt>{{ nameField.label }}</dt>
          <dd>{{ company.name }}</dd>
        </div>
        <div>
          <dt>{{ taxField.label }}</dt>
          <dd class="num">{{ company.tax_id }}</dd>
        </div>
        <div>
          <dt>{{ industryField.label }}</dt>
          <dd>{{ industryName }}</dd>
        </div>
        <div>
          <dt>建立時間</dt>
          <dd>{{ formatDateTime(company.created_at) }}</dd>
        </div>
      </dl>
      <div v-if="!editing && can('company:manage')" class="ppage__actions">
        <button type="button" class="btn" data-testid="profile-edit" @click="startEdit">修改名稱或產業</button>
      </div>
    </section>
    <ModulesSection v-if="company" />
    <ErpSettingsSection v-if="company && company.modules.some((m) => ['inventory', 'purchasing', 'sales', 'retail'].includes(m)) && can('company:read')" />
  </div>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.profile {
  display: grid;
  gap: 12px;
  margin: 0;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 200px), 1fr));
}
.profile dt {
  font-size: 0.75rem;
  letter-spacing: 0.08em;
  color: var(--ink-dim);
}
.profile dd {
  margin: 2px 0 0;
  font-size: 1.05rem;
}
</style>
