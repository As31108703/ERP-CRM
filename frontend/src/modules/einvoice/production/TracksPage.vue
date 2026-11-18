<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { EinvTrack, EinvTracks } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { count, EINV_API, fetchTracks, mutationWarnings, periodLabel, periodsFrom, SETUP_PATH, taipeiTime } from "./api";
import "./einvoice.css";

/**
 * 字軌（§5.13）：本期與下期的字軌區間、已用、剩餘與預估用完日期（後端的 `run_out_label`）。
 * 提醒（號碼不足、還沒有字軌、還沒在加值中心設定）照登後端的 `warnings`；號碼不足時另附「怎麼申請增加」。
 * 「同步字軌」與「新增字軌區間」照後端的 `actions` 顯示；新增時的區間檢查由後端回覆，訊息照登。
 */
const store = useWorkspaceStore();
/** 設定精靈要 `einvoice:manage`（與路由的權限相同）；沒有權限時不給連結。 */
const canManage = computed(() => (store.companyView?.permissions ?? []).includes("einvoice:manage"));

const data = ref<EinvTracks | null>(null);
const loadError = ref("");
const error = ref("");
const notices = ref<string[]>([]);
const form = ref({ period: "", track: "", start_no: "", end_no: "" });

async function load(): Promise<void> {
  loadError.value = "";
  try {
    data.value = await fetchTracks();
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  }
}

/** 依期別分組（後端已依期別、字軌、起號排序）。 */
const groups = computed(() => {
  const out: { period: string; label: string; rows: EinvTrack[] }[] = [];
  for (const t of data.value?.items ?? []) {
    const last = out[out.length - 1];
    if (last && last.period === t.period) last.rows.push(t);
    else out.push({ period: t.period, label: t.period_label, rows: [t] });
  }
  return out;
});
const anyLow = computed(() => (data.value?.items ?? []).some((t) => t.low) || (data.value?.warnings ?? []).some((w) => w.code === "track_low"));
/** 新增區間可選的期別：本期與下期（以臺灣日期計算）。 */
const periodChoices = computed(() => periodsFrom(new Date(), 2, 1).map((code) => ({ value: code, label: periodLabel(code) })));

/** 號碼欄位：8 位數字以內的整數；不是數字時原樣送出字串，讓後端回覆格式問題。 */
function number(text: string): number | string {
  const t = text.trim();
  return /^\d{1,8}$/.test(t) ? Number(t) : t;
}

async function run(path: string, body: Record<string, unknown>, done: string): Promise<boolean> {
  if (store.busy) return false;
  error.value = "";
  notices.value = [];
  const res = await store.run("POST", path, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return false;
  }
  notices.value = [done, ...mutationWarnings(res)];
  await load();
  return true;
}

function sync(): void {
  void run(EINV_API.tracksSync, {}, "已向加值中心同步字軌。");
}

async function add(): Promise<void> {
  const f = form.value;
  const body = { period: f.period || periodChoices.value[0].value, track: f.track.trim().toUpperCase(), start_no: number(f.start_no), end_no: number(f.end_no) };
  if (await run(EINV_API.tracks, body, `已新增字軌 ${body.track} 的區間。`)) form.value = { period: "", track: "", start_no: "", end_no: "" };
}

const pad = (n: number): string => String(n).padStart(8, "0");

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-einv-tracks">
    <PageHead code="EIV" title="字軌" lead="發票號碼來自財政部配給你的字軌。這裡看本期與下期還剩多少號碼、大概什麼時候用完。">
      <RouterLink v-if="canManage" :to="SETUP_PATH" class="btn" data-testid="tracks-setup-link">電子發票設定</RouterLink>
    </PageHead>
    <p v-if="loadError" class="ppage__error" role="alert" data-testid="tracks-load-error">{{ loadError }}</p>
    <p v-else-if="!data" class="ppage__meta" role="status">讀取中…</p>

    <template v-if="data">
      <section v-if="data.warnings.length" class="ppage__section" data-testid="tracks-warnings">
        <p v-for="w in data.warnings" :key="`${w.code}:${w.period ?? ''}`" class="erp-void" role="status" :data-testid="`tracks-warning-${w.code}`">{{ w.label }}</p>
        <details v-if="anyLow" class="einv-help" data-testid="tracks-how-to">
          <summary>怎麼申請增加字軌？</summary>
          <ol>
            <li>向所在地國稅局申請增加電子發票配號（說明這一期的開立量）。</li>
            <li>核准後，到財政部電子發票整合服務平台取號，並把新的字軌授權給綠界。</li>
            <li>回到這裡按「同步字軌」；如果綠界還沒設定，按「新增字軌區間」填入新的區間。</li>
          </ol>
          <a href="https://www.einvoice.nat.gov.tw/" target="_blank" rel="noopener noreferrer">財政部電子發票整合服務平台</a>
        </details>
      </section>

      <section class="ppage__section">
        <div class="ppage__section-head">
          <h2 class="ppage__section-title">字軌區間</h2>
          <button v-if="data.actions.sync" type="button" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="tracks-sync" @click="sync">同步字軌</button>
        </div>
        <p v-if="data.synced_at" class="ppage__meta">上次同步：{{ taipeiTime(data.synced_at) }}</p>
        <p v-if="!groups.length" class="ppage__empty" data-testid="tracks-empty">還沒有字軌。請先在財政部平台取號並授權給綠界，再按「同步字軌」。</p>
        <div v-for="g in groups" :key="g.period" class="einv-track-group" :data-testid="`tracks-period-${g.period}`">
          <h3 class="einv-track-group__title">{{ g.label }}</h3>
          <p v-if="g.rows[0].run_out_label" class="ppage__meta" :data-testid="`tracks-runout-${g.period}`">{{ g.rows[0].run_out_label }}</p>
          <table class="einv-table einv-table--cards">
            <thead>
              <tr><th>字軌</th><th>號碼區間</th><th>狀態</th><th class="num">已用</th><th class="num">剩餘</th></tr>
            </thead>
            <tbody>
              <tr v-for="t in g.rows" :key="`${t.track}:${t.start_no}`" :class="{ 'einv-track--low': t.low }" data-testid="tracks-row">
                <td data-label="字軌">{{ t.track }}</td>
                <td data-label="號碼區間" class="num">{{ pad(t.start_no) }}–{{ pad(t.end_no) }}</td>
                <td data-label="狀態">{{ t.status_label ?? "" }}</td>
                <td data-label="已用" class="num">{{ count(t.used_count) }}</td>
                <td data-label="剩餘" class="num" data-testid="tracks-remaining">{{ count(t.remaining) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section v-if="data.actions.add" class="ppage__section">
        <h2 class="ppage__section-title">新增字軌區間</h2>
        <p class="ppage__meta">起始號碼尾數要是 00 或 50，結束號碼尾數要是 49 或 99（綠界以 50 張為一組）。</p>
        <form class="einv-track-form" novalidate data-testid="tracks-add-form" @submit.prevent="add">
          <label class="field">
            <span class="field__label">期別</span>
            <select v-model="form.period" data-testid="tracks-add-period">
              <option v-for="(p, i) in periodChoices" :key="p.value" :value="i === 0 ? '' : p.value">{{ p.label }}</option>
            </select>
          </label>
          <label class="field"><span class="field__label">字軌（兩個英文字母）</span><input v-model="form.track" type="text" maxlength="2" autocomplete="off" data-testid="tracks-add-track" /></label>
          <label class="field"><span class="field__label">起始號碼</span><input v-model="form.start_no" type="text" inputmode="numeric" maxlength="8" data-testid="tracks-add-start" /></label>
          <label class="field"><span class="field__label">結束號碼</span><input v-model="form.end_no" type="text" inputmode="numeric" maxlength="8" data-testid="tracks-add-end" /></label>
          <div class="ppage__actions"><button type="submit" class="btn btn--primary" :disabled="store.busy || !form.track.trim()" data-testid="tracks-add-submit">新增區間</button></div>
        </form>
      </section>

      <p v-for="n in notices" :key="n" class="ppage__ok" role="status" data-testid="tracks-notice">{{ n }}</p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="tracks-error">{{ error }}</p>
    </template>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.einv-track-group {
  display: grid;
  gap: 4px;
  margin-top: 10px;
}
.einv-track-group__title {
  margin: 0;
  font-size: 0.95rem;
}
.einv-track--low td {
  color: var(--warn, var(--danger));
}
.einv-track-form {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 12px;
  align-items: flex-end;
}
.einv-track-form .field {
  flex: 1 1 140px;
}
.einv-help {
  margin-top: 8px;
}
.einv-help summary {
  cursor: pointer;
  font-weight: 600;
}
.einv-help ol {
  margin: 6px 0;
  padding-left: 1.4em;
}
</style>
