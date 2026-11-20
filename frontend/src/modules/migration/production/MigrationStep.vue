<script setup lang="ts">
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";
import type { MigrationBatch, MigrationStep } from "../../../api/types";
import { formatDateTime } from "../../../lib/format";
import { downloadFile } from "../../../lib/download";
import { useAuthStore } from "../../../stores/auth";
import { useWorkspaceStore } from "../../../stores/workspace";
import StatusSignal from "../../../ui/StatusSignal.vue";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import ImportWizard from "../../shared/production/ImportWizard.vue";
import { MIGRATION_API, type StepGroup } from "./migrationApi";
import { batchState, stepState } from "./stepState";

/**
 * 精靈的一步（搬遷種類）：同一步可能有附屬的種類（商品的「組合商品組成」、供應商的「會員」、
 * 科目期初餘額的「新增科目」），每個種類各有三個入口：「下載範本」「上傳檔案」
 * 「我沒有這類資料，略過」（`migration.skip_step`；略過後可以取消）。
 * 下面列出這個種類還沒過期的匯入批次：還沒確認、寫入中或寫入失敗的批次可以打開繼續處理；
 * 寫入失敗只是提醒（整批沒有寫入，裁定 I-3）；期初庫存已寫入的批次可以作廢後重新匯入，
 * 作廢的批次標「已作廢」，全部作廢時這一步回到「還沒做」。
 * 鎖住的種類（要的模組沒有啟用）不顯示入口，照登後端的 `locked_reason` 與 `locked_link`（例如
 * 「前往啟用模組」）；舊的回應沒有時說明「〈模組名稱〉模組完成後開放」（名稱是後端的 `requires_module_label`）。目前的人沒有這一步的權限（後端的 `writable`）時，上傳與略過停用，
 * 並顯示後端的 `reason`。完成開帳後不再提供上傳、略過與打開批次。
 */
const props = defineProps<{ group: StepGroup; n: number; title: string; completed: boolean }>();
const emit = defineEmits<{ changed: [] }>();

const store = useWorkspaceStore();
const auth = useAuthStore();
const { can } = usePermissions();
const error = ref("");
/** 打開中的匯入精靈：種類與（繼續處理時的）批次 id。 */
const active = ref<{ kind: string; resume?: string; seq: number } | null>(null);
let seq = 0;

const OPENING_STOCK = "migration.opening_stock";
const ACCOUNT_BALANCE = "migration.account_balance";

const key = computed(() => props.group.main.key);
const canInvite = computed(() => auth.isCloud && can("company:manage_engagements"));

/** 鎖住的說明：照登後端的 `locked_reason`；舊的回應沒有時沿用「〈模組名稱〉模組完成後開放」。 */
function lockedText(step: MigrationStep): string {
  return step.locked_reason || `${step.requires_module_label ?? step.requires_module ?? ""}模組完成後開放`;
}
/** 後端給的連結（例如「前往啟用模組」）；格式不對時不顯示。 */
function lockedLink(step: MigrationStep): { label: string; to: string } | null {
  const l = step.locked_link;
  return l && typeof l.label === "string" && l.label && typeof l.to === "string" && l.to.startsWith("/") ? l : null;
}
/** 後端沒給 `writable`（舊回應）時當作可以，交給後端判斷。 */
const writable = (step: MigrationStep): boolean => step.writable !== false;

async function template(step: MigrationStep): Promise<void> {
  error.value = (await downloadFile(MIGRATION_API.template(step.key), `${step.label}範本.xlsx`)) ?? "";
}

async function setSkipped(step: MigrationStep, skipped: boolean): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const res = await store.run("POST", skipped ? MIGRATION_API.skip : MIGRATION_API.unskip, { kind: step.key }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  emit("changed");
}

async function voidBatch(b: MigrationBatch): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const res = await store.run("POST", MIGRATION_API.voidOpeningBatch, { batch_id: b.id }, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  emit("changed");
}

function open(kind: string, resume?: string): void {
  error.value = "";
  active.value = { kind, resume, seq: ++seq };
}

function finished(): void {
  emit("changed");
}

const resumable = (step: MigrationStep, b: MigrationBatch): boolean => b.status !== "committed" && !props.completed && writable(step);
const voidable = (step: MigrationStep, b: MigrationBatch): boolean => step.key === OPENING_STOCK && b.status === "committed" && !b.voided && !props.completed && writable(step);
</script>

<template>
  <section class="ppage__section mig-step" :data-testid="`mig-step-panel-${key}`" :aria-labelledby="`mig-step-title-${n}`">
    <h2 :id="`mig-step-title-${n}`" class="ppage__section-title">第 {{ n }} 步：{{ title }}</h2>
    <p class="ppage__lead">從舊系統匯出這類資料，照範本整理後上傳。沒有這類資料的話，按「我沒有這類資料，略過」。</p>
    <p v-if="key === OPENING_STOCK" class="erp-void" data-testid="mig-note-opening-stock">開帳前請把工單結案；期初庫存只填原料、半成品、成品。</p>
    <template v-if="key === ACCOUNT_BALANCE">
      <p class="erp-void" data-testid="mig-note-control-move">
        注意：在有系統用途的科目（例如應收帳款、存貨）底下新增第一個子科目時，原來的科目會變成不能直接記帳的彙總科目，它的系統用途會移到新的子科目。預檢會逐列提醒，請確認後再匯入。
      </p>
      <p v-if="canInvite" class="ppage__actions">
        <RouterLink to="/company/engagements" class="btn btn--ghost btn--sm" data-testid="mig-invite-bookkeeper">邀請記帳士來做這一步</RouterLink>
      </p>
    </template>
    <p v-if="completed" class="ppage__meta">已經完成開帳；要修改搬遷的資料，請先到最後一步「重新開帳」。</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="mig-step-error">{{ error }}</p>

    <article v-for="step in group.kinds" :key="step.key" class="mig-kind" :data-testid="`mig-kind-${step.key}`">
      <header class="mig-kind__head">
        <h3 class="mig-kind__title">{{ step.label }}</h3>
        <StatusSignal :tone="stepState(step).tone" :label="stepState(step).label" />
      </header>
      <p v-if="step.status === 'locked'" class="ppage__meta mig-kind__locked">
        <span :data-testid="`mig-locked-${step.key}`">{{ lockedText(step) }}</span>
        <RouterLink v-if="lockedLink(step)" :to="lockedLink(step)!.to" class="btn btn--ghost btn--sm" :data-testid="`mig-locked-link-${step.key}`">
          {{ lockedLink(step)!.label }}
        </RouterLink>
      </p>
      <div v-else-if="!completed" class="ppage__actions">
        <button type="button" class="btn btn--ghost btn--sm" :data-testid="`mig-template-${step.key}`" @click="template(step)">下載範本</button>
        <button type="button" class="btn btn--sm btn--primary" :disabled="!writable(step)" :aria-describedby="writable(step) ? undefined : `mig-reason-${n}-${step.key}`" :data-testid="`mig-upload-${step.key}`" @click="open(step.key)">上傳檔案</button>
        <button v-if="step.skipped" type="button" class="btn btn--ghost btn--sm" :disabled="store.busy || !writable(step)" :data-testid="`mig-unskip-${step.key}`" @click="setSkipped(step, false)">取消略過</button>
        <button v-else-if="step.status !== 'done'" type="button" class="btn btn--ghost btn--sm" :disabled="store.busy || !writable(step)" :data-testid="`mig-skip-${step.key}`" @click="setSkipped(step, true)">我沒有這類資料，略過</button>
      </div>
      <p v-if="step.status !== 'locked' && !completed && !writable(step)" :id="`mig-reason-${n}-${step.key}`" class="ppage__meta" :data-testid="`mig-reason-${step.key}`">{{ step.reason }}</p>

      <ul v-if="step.batches.length" class="ppage__list mig-kind__batches" :data-testid="`mig-batches-${step.key}`">
        <li v-for="(b, i) in step.batches" :key="b.id" class="ppage__row" :data-testid="`mig-batch-${b.id}`">
          <div class="ppage__main">
            <span class="ppage__name">第 {{ i + 1 }} 批</span>
            <span class="ppage__meta">{{ b.rows }} 列{{ b.committed_at ? ` · ${formatDateTime(b.committed_at)} 匯入` : "" }}</span>
          </div>
          <StatusSignal :tone="batchState(b).tone" :label="batchState(b).label" :pulse="b.status === 'committing'" />
          <span class="ppage__actions">
            <button v-if="resumable(step, b)" type="button" class="btn btn--ghost btn--sm" :data-testid="`mig-batch-open-${b.id}`" @click="open(step.key, b.id)">打開</button>
            <button v-if="voidable(step, b)" type="button" class="btn btn--ghost btn--sm" :disabled="store.busy" :data-testid="`mig-batch-void-${b.id}`" @click="voidBatch(b)">作廢後重新匯入</button>
          </span>
        </li>
      </ul>

      <div v-if="active && active.kind === step.key" class="mig-kind__wizard">
        <div class="ppage__section-head">
          <h3>{{ active.resume ? "繼續處理這批資料" : `上傳${step.label}` }}</h3>
          <button type="button" class="btn btn--ghost btn--sm" data-testid="mig-wizard-close" @click="active = null">收起</button>
        </div>
        <ImportWizard
          :key="active.seq"
          :kind="step.key"
          :params="{}"
          :template-url="MIGRATION_API.template(step.key)"
          :template-name="`${step.label}範本.xlsx`"
          existing-policy
          :resume-id="active.resume"
          background
          @done="finished"
          @failed="finished"
        />
      </div>
    </article>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.mig-step {
  display: grid;
  gap: 12px;
}
.mig-kind {
  display: grid;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
}
.mig-kind__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.mig-kind__title {
  margin: 0;
  font-size: 1rem;
}
.mig-kind__locked {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
  overflow-wrap: anywhere;
}
.mig-kind__wizard {
  display: grid;
  gap: 8px;
  min-width: 0;
}
</style>
