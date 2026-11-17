<script setup lang="ts">
import { computed, onMounted, reactive, ref, shallowRef } from "vue";
import type { ApiError } from "../../../api/client";
import type { AccSettingsOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { ACC_API, asApiError, fetchAccOptions, fetchSettings, type AccOption } from "./components/accountingApi";
import PlainError from "./components/PlainError.vue";
import LoadingNote from "./components/LoadingNote.vue";

/**
 * 會計設定：會計年度從幾月開始、營業稅幾個月報一次、月結前要不要先請記帳士確認。
 * 科目表範本在建立公司時決定，這裡只顯示。修改需要 `accounting:settings`；已鎖定的欄位以後端的旗標為準。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const canEdit = computed(() => can("accounting:settings"));

const settings = shallowRef<AccSettingsOut | null>(null);
const vatCycles = shallowRef<AccOption[]>([]);
const counties = shallowRef<AccOption[]>([]);
const filerModes = shallowRef<AccOption[]>([]);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");
const v = reactive({ fiscal_start_month: 1, vat_cycle: "", require_review_before_close: false });
const MONTHS = Array.from({ length: 12 }, (_, i) => i + 1);

/** 營業稅申報人資料（401 申報書檔與媒體檔的表頭）；格式由後端檢查，錯誤訊息照登。 */
const FILER_KEYS = [
  "vat_tax_registration_no",
  "vat_county_code",
  "vat_filer_mode",
  "vat_filer_id",
  "vat_filer_name",
  "vat_filer_phone_area",
  "vat_filer_phone",
  "vat_filer_phone_ext",
  "vat_agent_registration_no",
] as const;
type FilerKey = (typeof FILER_KEYS)[number];
const filer = reactive<Record<FilerKey, string>>(Object.fromEntries(FILER_KEYS.map((k) => [k, ""])) as Record<FilerKey, string>);
/** 委任申報（代號 2）才需要代理申報人登錄字號。 */
const AGENT_MODE = "2";

function fill(s: AccSettingsOut): void {
  settings.value = s;
  v.fiscal_start_month = s.fiscal_start_month;
  v.vat_cycle = s.vat_cycle;
  v.require_review_before_close = s.require_review_before_close;
  for (const k of FILER_KEYS) filer[k] = s[k] ?? "";
}

async function load(): Promise<void> {
  loadError.value = null;
  try {
    fill(await fetchSettings());
  } catch (err) {
    loadError.value = asApiError(err, "讀不到會計設定，請稍後再試。");
  }
}
async function loadOptions(): Promise<void> {
  try {
    const options = await fetchAccOptions();
    vatCycles.value = options.vat_cycles;
    counties.value = options.vat_counties;
    filerModes.value = options.vat_filer_modes;
  } catch {
    vatCycles.value = [];
  }
}
onMounted(() => {
  void load();
  void loadOptions();
});

/** 選項讀不到時仍顯示目前的值（後端給的名稱），避免下拉變成空白。 */
function withCurrent(options: AccOption[], value: string, label: string | null | undefined): AccOption[] {
  if (!value || options.some((o) => o.value === value)) return options;
  return [{ value, label: label || "（目前的設定）" }, ...options];
}
const countyOptions = computed(() => withCurrent(counties.value, settings.value?.vat_county_code ?? "", settings.value?.vat_county_label));
const filerModeOptions = computed(() => withCurrent(filerModes.value, settings.value?.vat_filer_mode ?? "", settings.value?.vat_filer_mode_label));

/** 營業稅申報週期的選項來自後端；讀不到時仍顯示目前的值，避免下拉變成空白。 */
const cycleOptions = computed<AccOption[]>(() => {
  const s = settings.value;
  if (!s || vatCycles.value.some((o) => o.value === s.vat_cycle)) return vatCycles.value;
  return [{ value: s.vat_cycle, label: "（目前的設定）" }, ...vatCycles.value];
});

async function submit(): Promise<void> {
  const s = settings.value;
  if (!s || store.busy) return;
  error.value = null;
  notice.value = "";
  const body: Record<string, unknown> = {};
  if (v.fiscal_start_month !== s.fiscal_start_month) body.fiscal_start_month = v.fiscal_start_month;
  if (v.vat_cycle !== s.vat_cycle) body.vat_cycle = v.vat_cycle;
  if (v.require_review_before_close !== s.require_review_before_close) body.require_review_before_close = v.require_review_before_close;
  for (const k of FILER_KEYS) {
    const now = filer[k].trim();
    if (now !== (s[k] ?? "")) body[k] = now === "" ? null : now;
  }
  if (Object.keys(body).length === 0) {
    notice.value = "沒有變更。";
    return;
  }
  const res = await store.run("PATCH", ACC_API.settings, body, { localError: true, recordVersion: s.row_version });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    await load();
    return;
  }
  notice.value = "已儲存。";
  await load();
}
</script>

<template>
  <div class="ppage" data-testid="page-acc-settings">
    <PageHead code="SET" title="會計設定" lead="會計年度、營業稅申報週期與申報人資料、月結的確認方式。" />
    <PlainError :error="loadError" testid="accset-load-error" />
    <LoadingNote v-if="!settings && !loadError" testid="accset-loading" />
    <section v-if="settings" class="ppage__section">
      <form class="ppage__form" novalidate data-testid="accset-form" @submit.prevent="submit">
        <div class="field">
          <span class="field__label">科目表範本</span>
          <span data-testid="accset-coa">{{ settings.coa_template_label || "官方《商業會計項目表》" }}</span>
          <span class="field__hint">依建立公司的年度選定官方《商業會計項目表》的版本，之後不會自動變更。</span>
        </div>
        <label class="field">
          <span class="field__label">會計年度從幾月開始</span>
          <select v-model.number="v.fiscal_start_month" :disabled="!canEdit || settings.fiscal_year_locked" data-testid="accset-fiscal-start">
            <option v-for="m in MONTHS" :key="m" :value="m">{{ m }} 月</option>
          </select>
          <span v-if="settings.fiscal_year_locked" class="field__hint" data-testid="accset-fiscal-locked">已經有過帳的傳票，會計年度不能再改。</span>
          <span v-else class="field__hint">大多數公司從 1 月開始；不確定請問記帳士。</span>
        </label>
        <label class="field">
          <span class="field__label">營業稅申報週期</span>
          <select v-model="v.vat_cycle" :disabled="!canEdit || settings.vat_cycle_locked" data-testid="accset-vat-cycle">
            <option v-for="o in cycleOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
          <span v-if="settings.vat_cycle_locked" class="field__hint" data-testid="accset-vat-locked">申報週期已經鎖定，不能再改；需要調整請洽記帳士。</span>
        </label>
        <label class="ppage__check">
          <input v-model="v.require_review_before_close" type="checkbox" :disabled="!canEdit" data-testid="accset-review" />
          月結前要先請記帳士確認傳票
        </label>
        <fieldset class="accset-filer" data-testid="accset-filer">
          <legend class="field__label">營業稅申報人資料</legend>
          <p class="field__hint">下載的 401 申報書檔與進銷項媒體檔會用到；沒填的欄位在檔案裡是空白，要在財政部的申報系統補上。</p>
          <label class="field">
            <span class="field__label">稅籍編號（9 位數字）</span>
            <input v-model="filer.vat_tax_registration_no" inputmode="numeric" maxlength="9" :disabled="!canEdit" data-testid="accset-tax-reg" />
          </label>
          <label class="field">
            <span class="field__label">縣市別</span>
            <select v-model="filer.vat_county_code" :disabled="!canEdit" data-testid="accset-county">
              <option value="">（還沒選）</option>
              <option v-for="o in countyOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">申報方式</span>
            <select v-model="filer.vat_filer_mode" :disabled="!canEdit" data-testid="accset-filer-mode">
              <option value="">（還沒選）</option>
              <option v-for="o in filerModeOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
            </select>
          </label>
          <label class="field">
            <span class="field__label">申報人身分證統一編號</span>
            <input v-model="filer.vat_filer_id" maxlength="10" autocomplete="off" :disabled="!canEdit" data-testid="accset-filer-id" />
          </label>
          <label class="field">
            <span class="field__label">申報人姓名</span>
            <input v-model="filer.vat_filer_name" maxlength="12" :disabled="!canEdit" data-testid="accset-filer-name" />
          </label>
          <div class="ppage__inline">
            <label class="field">
              <span class="field__label">電話區域碼</span>
              <input v-model="filer.vat_filer_phone_area" inputmode="numeric" maxlength="4" :disabled="!canEdit" data-testid="accset-phone-area" />
            </label>
            <label class="field">
              <span class="field__label">電話</span>
              <input v-model="filer.vat_filer_phone" inputmode="numeric" maxlength="11" :disabled="!canEdit" data-testid="accset-phone" />
            </label>
            <label class="field">
              <span class="field__label">分機</span>
              <input v-model="filer.vat_filer_phone_ext" inputmode="numeric" maxlength="5" :disabled="!canEdit" data-testid="accset-phone-ext" />
            </label>
          </div>
          <label v-if="filer.vat_filer_mode === AGENT_MODE" class="field">
            <span class="field__label">代理申報人登錄（文）字號</span>
            <input v-model="filer.vat_agent_registration_no" maxlength="50" :disabled="!canEdit" data-testid="accset-agent-no" />
          </label>
        </fieldset>
        <p v-if="settings.opening_skipped" class="ppage__lead" data-testid="accset-opening-skipped">期初餘額：從開始使用那天起算，沒有輸入期初餘額。</p>
        <PlainError :error="error" testid="accset-error" />
        <p v-if="notice" class="acc-notice" role="status" data-testid="accset-notice">{{ notice }}</p>
        <div v-if="canEdit" class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="accset-save">儲存</button>
        </div>
        <p v-else class="ppage__lead">你的角色可以查看會計設定，但沒有修改的權限。</p>
      </form>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.accset-filer {
  display: grid;
  gap: 8px;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 8px 12px 12px;
  margin: 0;
}
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
