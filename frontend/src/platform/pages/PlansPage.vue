<script setup lang="ts">
import { nextTick, onMounted, reactive, ref, shallowRef } from "vue";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import { errorText, get, money, PLATFORM_API, write, type PlansView, type PlatformPlan } from "../platformApi";

/**
 * 方案設定（`plans.manage`，管理員）：所有方案（含停用與試用方案），可以新增與修改。
 * 模組名稱照登後端（`modules`）；人數、筆數上限與 API 金鑰數留空代表不限。
 * 修改只送有變更的欄位；新增與修改都是敏感操作，後端要求重新輸入驗證碼時開重新驗證對話框。
 * 降級或停用方案不刪除任何資料，已訂閱的公司照原方案計算到下一期。
 */
const view = shallowRef<PlansView | null>(null);
const loadError = ref("");
const done = ref("");
const resultEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loadError.value = "";
  try {
    view.value = await get<PlansView>(PLATFORM_API.plans);
  } catch (err) {
    loadError.value = errorText(err);
  }
}
onMounted(load);

const INT_FIELDS = [
  { name: "monthly_price", label: "月繳價格（元）", nullable: false },
  { name: "yearly_price", label: "年繳價格（元）", nullable: false },
  { name: "extra_seat_monthly_price", label: "加購人數月繳（元／人）", nullable: false },
  { name: "extra_seat_yearly_price", label: "加購人數年繳（元／人）", nullable: false },
  { name: "seats", label: "人數上限（留空為不限）", nullable: true },
  { name: "record_limit", label: "每種資料的筆數上限（留空為不限）", nullable: true },
  { name: "api_keys", label: "API 金鑰數（留空為不限）", nullable: true },
  { name: "rate_limit_per_minute", label: "每分鐘寫入次數", nullable: false },
  { name: "sort", label: "排序", nullable: false },
] as const;
type IntField = (typeof INT_FIELDS)[number]["name"];

const editing = shallowRef<PlatformPlan | null>(null);
const creating = ref(false);
const open = ref(false);
const busy = ref(false);
const error = ref("");
const formId = "pf-plan-form";
const form = reactive({
  code: "",
  name: "",
  active: true,
  modules: [] as string[],
  ints: {} as Record<IntField, string>,
});

function fill(plan: PlatformPlan | null): void {
  form.code = plan?.code ?? "";
  form.name = plan?.name ?? "";
  form.active = plan?.active ?? true;
  form.modules = [...(plan?.modules ?? [])];
  for (const f of INT_FIELDS) {
    const v = plan ? plan[f.name] : f.name === "rate_limit_per_minute" ? 600 : f.nullable ? null : 0;
    form.ints[f.name] = v === null ? "" : String(v);
  }
}

function startCreate(): void {
  editing.value = null;
  creating.value = true;
  fill(null);
  error.value = "";
  done.value = "";
  open.value = true;
}

function startEdit(plan: PlatformPlan): void {
  editing.value = plan;
  creating.value = false;
  fill(plan);
  error.value = "";
  done.value = "";
  open.value = true;
}

function close(): void {
  if (!busy.value) open.value = false;
}

/** 表單 → 欄位值；格式不對時回傳說明。 */
function values(): Record<string, unknown> | string {
  const out: Record<string, unknown> = { name: form.name.trim(), active: form.active, modules: [...form.modules] };
  for (const f of INT_FIELDS) {
    const raw = form.ints[f.name].trim();
    if (raw === "" && f.nullable) {
      out[f.name] = null;
      continue;
    }
    const n = Number(raw);
    if (raw === "" || !Number.isInteger(n)) return `「${f.label}」請輸入整數。`;
    out[f.name] = n;
  }
  return out;
}

function sameList(a: unknown, b: unknown): boolean {
  return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((x, i) => x === b[i]);
}

async function submit(): Promise<void> {
  if (busy.value) return;
  const next = values();
  if (typeof next === "string") {
    error.value = next;
    return;
  }
  const plan = editing.value;
  let body: Record<string, unknown> = next;
  if (plan) {
    // 只送有變更的欄位（模組依後端的登記順序比較）
    const order = view.value?.modules.map((m) => m.code) ?? [];
    const sorted = (list: string[]) => [...list].sort((a, b) => order.indexOf(a) - order.indexOf(b));
    body = {};
    for (const [k, v] of Object.entries(next)) {
      const before = (plan as unknown as Record<string, unknown>)[k];
      if (k === "modules" ? !sameList(sorted(v as string[]), before) : v !== before) body[k] = v;
    }
    if (Object.keys(body).length === 0) {
      error.value = "沒有修改任何欄位。";
      return;
    }
  } else {
    body = { code: form.code.trim(), ...next };
  }
  busy.value = true;
  error.value = "";
  try {
    if (plan) await write("PATCH", PLATFORM_API.plan(plan.code), body);
    else await write("POST", PLATFORM_API.plans, body);
    open.value = false;
    done.value = plan ? `已更新方案「${String(next.name)}」。` : `已新增方案「${String(next.name)}」。`;
    await load();
    await nextTick();
    resultEl.value?.focus();
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}

function limit(n: number | null): string {
  return n === null ? "不限" : String(n);
}
</script>

<template>
  <div class="pf-page" data-testid="platform-plans">
    <PageHead code="PLATFORM · PLANS" title="方案設定" lead="方案的價格、人數、筆數上限與包含的模組。停用的方案新公司選不到，已訂閱的公司照原方案計算到下一期。">
      <button type="button" class="btn btn--primary" :disabled="!view" data-testid="plans-create" @click="startCreate">新增方案</button>
    </PageHead>
    <p v-if="loadError" class="pf-error" role="alert" data-testid="plans-error">{{ loadError }}</p>
    <div ref="resultEl" tabindex="-1" class="pf-result">
      <p v-if="done" class="pf-ok" role="status" data-testid="plans-done">{{ done }}</p>
    </div>

    <section v-if="view" class="pf-section">
      <table class="pf-table" data-testid="plans-table">
        <caption class="sr-only">方案清單</caption>
        <thead>
          <tr>
            <th scope="col">方案</th>
            <th scope="col">價格</th>
            <th scope="col">人數</th>
            <th scope="col">筆數上限</th>
            <th scope="col">模組</th>
            <th scope="col">狀態</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in view.plans" :key="p.code" :data-testid="`plan-row-${p.code}`">
            <td data-label="方案">{{ p.name }} <span class="num">（{{ p.code }}）</span></td>
            <td data-label="價格">月繳 {{ money(p.monthly_price) }}・年繳 {{ money(p.yearly_price) }}</td>
            <td data-label="人數">{{ limit(p.seats) }}</td>
            <td data-label="筆數上限">{{ limit(p.record_limit) }}</td>
            <td data-label="模組">{{ p.module_labels.join("、") || "—" }}</td>
            <td data-label="狀態">
              <span class="badge" :class="p.active ? 'badge--ok' : 'badge--muted'">{{ p.active ? "啟用" : "停用" }}</span>
            </td>
            <td data-label="操作">
              <button type="button" class="btn btn--sm" :data-testid="`plan-edit-${p.code}`" @click="startEdit(p)">修改</button>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <Dialog :open="open" :title="creating ? '新增方案' : '修改方案'" wide @close="close">
      <form :id="formId" class="pf-form" novalidate data-testid="plan-form" @submit.prevent="submit">
        <div class="pf-grid">
          <label v-if="creating" class="field">
            <span class="field__label">方案代碼</span>
            <input v-model="form.code" type="text" maxlength="32" autocomplete="off" spellcheck="false" required data-testid="plan-code" />
            <span class="field__hint">小寫英文字母開頭，之後不能修改。</span>
          </label>
          <label class="field">
            <span class="field__label">方案名稱</span>
            <input v-model="form.name" type="text" maxlength="50" required data-testid="plan-name" />
          </label>
          <label v-for="f in INT_FIELDS" :key="f.name" class="field">
            <span class="field__label">{{ f.label }}</span>
            <input v-model="form.ints[f.name]" type="number" step="1" min="0" inputmode="numeric" class="num" :data-testid="`plan-${f.name}`" />
          </label>
        </div>
        <fieldset class="pf-checks" data-testid="plan-modules">
          <legend>包含的模組</legend>
          <label v-for="m in view?.modules ?? []" :key="m.code" class="pf-check">
            <input v-model="form.modules" type="checkbox" :value="m.code" />
            <span>{{ m.label }}</span>
          </label>
        </fieldset>
        <label class="pf-check">
          <input v-model="form.active" type="checkbox" data-testid="plan-active" />
          <span>啟用（新公司可以選這個方案）</span>
        </label>
        <p v-if="error" class="pf-error" role="alert" data-testid="plan-error">{{ error }}</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="close">取消</button>
        <button type="submit" class="btn btn--primary" :form="formId" :disabled="busy" data-testid="plan-submit">
          {{ busy ? "處理中…" : creating ? "新增" : "儲存" }}
        </button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.pf-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 220px), 1fr));
  gap: 12px;
}
.pf-result {
  outline: none;
}
.pf-result:empty {
  display: none;
}
</style>
