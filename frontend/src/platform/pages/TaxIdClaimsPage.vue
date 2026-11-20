<script setup lang="ts">
import { nextTick, onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import { errorText, get, LAUNCH_API, write, type Option, type TaxIdClaimRow, type TaxIdClaimsView } from "../platformApi";

/**
 * 統一編號申請（`tax_id_claims.manage`：管理員）：統一編號被別人先建立公司時，真正的公司提出的申請，
 * 與目前持有這個統一編號的公司（建立時間、訂閱狀態、是否付過費）。核對公司登記資料後：
 * - 釋出：效果不可逆（原公司暫停使用、90 天後刪除），要重新驗證，並再輸入一次統一編號確認；
 * - 駁回：通知申請人。
 * 狀態名稱、選項與錯誤訊息（例如已付費不能直接釋出）照登後端。
 */
const items = shallowRef<TaxIdClaimRow[]>([]);
const statusOptions = shallowRef<Option[]>([]);
/** 篩選：第一次讀取時採用後端給的預設（處理中）。 */
const status = ref<string | null>(null);
const loading = ref(false);
const loadError = ref("");
const done = ref("");
const doneEl = ref<HTMLElement | null>(null);

let seq = 0;
async function load(): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  loadError.value = "";
  try {
    let res = await get<TaxIdClaimsView>(LAUNCH_API.taxIdClaims, { status: status.value });
    if (mine !== seq) return;
    if (status.value === null) {
      status.value = res.default_status;
      if (res.default_status) res = await get<TaxIdClaimsView>(LAUNCH_API.taxIdClaims, { status: res.default_status });
      if (mine !== seq) return;
    }
    items.value = res.items;
    statusOptions.value = res.status_options;
  } catch (err) {
    if (mine === seq) loadError.value = errorText(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}
onMounted(load);

async function announce(text: string): Promise<void> {
  done.value = text;
  await load();
  await nextTick();
  doneEl.value?.focus();
}

// ── 釋出、駁回 ──
type Action = "release" | "reject";
const target = shallowRef<TaxIdClaimRow | null>(null);
const action = ref<Action | null>(null);
const confirmTax = ref("");
const busy = ref(false);
const error = ref("");
const formId = "pf-claim-action";

function open(claim: TaxIdClaimRow, next: Action): void {
  target.value = claim;
  action.value = next;
  confirmTax.value = "";
  error.value = "";
  done.value = "";
}

function close(): void {
  if (!busy.value) action.value = null;
}

async function submit(): Promise<void> {
  const claim = target.value;
  const kind = action.value;
  if (!claim || !kind || busy.value) return;
  error.value = "";
  if (kind === "release" && confirmTax.value.trim() !== claim.tax_id) {
    error.value = "請再輸入一次這個統一編號確認。";
    return;
  }
  busy.value = true;
  try {
    await write("POST", LAUNCH_API.taxIdClaimAction(claim.id, kind), kind === "release" ? { confirm_tax_id: confirmTax.value.trim() } : {});
    action.value = null;
    await announce(kind === "release" ? `已釋出統一編號 ${claim.tax_id}，並通知原公司的老闆與申請人。` : `已駁回統一編號 ${claim.tax_id} 的申請，並通知申請人。`);
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-tax-id-claims">
    <PageHead code="PLATFORM · TAX ID" title="統一編號申請" lead="統一編號被別人先建立公司時的申請。核對公司登記資料後釋出或駁回。" />
    <div class="pf-filters">
      <label class="field">
        <span class="field__label">狀態</span>
        <select v-model="status" data-testid="claims-status" :disabled="status === null" @change="load()">
          <option value="">全部</option>
          <option v-for="o in statusOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
    </div>
    <!-- 讀取失敗（包括第一次取得預設篩選失敗、篩選還不能選時）：可以直接重試 -->
    <div v-if="loadError" class="pf-actions">
      <p class="pf-error" role="alert" data-testid="claims-error">{{ loadError }}</p>
      <button type="button" class="btn btn--sm" :disabled="loading" data-testid="claims-retry" @click="load()">{{ loading ? "讀取中…" : "重新讀取" }}</button>
    </div>
    <div ref="doneEl" tabindex="-1" class="pf-result">
      <p v-if="done" class="pf-ok" role="status" data-testid="claims-done">{{ done }}</p>
    </div>

    <section class="pf-section">
      <p v-if="!loading && !loadError && items.length === 0" class="pf-empty" data-testid="claims-empty">沒有符合的申請。</p>
      <table v-else-if="items.length" class="pf-table" data-testid="claims-table">
        <caption class="sr-only">統一編號申請</caption>
        <thead>
          <tr>
            <th scope="col">統一編號</th>
            <th scope="col">申請人</th>
            <th scope="col">說明</th>
            <th scope="col">目前持有的公司</th>
            <th scope="col">狀態</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="c in items" :key="c.id" :data-testid="`claim-row-${c.id}`">
            <td data-label="統一編號" class="num">{{ c.tax_id }}</td>
            <td data-label="申請人">
              {{ c.claimant_email }}
              <span class="pf-sub">{{ formatDateTime(c.created_at) }} 申請</span>
            </td>
            <td data-label="說明" class="pf-pre">{{ c.note || "—" }}</td>
            <td data-label="目前持有的公司">
              <template v-if="c.holder">
                <RouterLink :to="{ name: 'company', params: { id: c.holder.company_id } }">{{ c.holder.name }}</RouterLink>
                <span class="pf-sub">
                  {{ formatDateTime(c.holder.created_at) }} 建立・{{ c.holder.subscription_status_label ?? "沒有訂閱" }}・{{ c.holder.paid ? "付過費" : "沒有付過費" }}
                </span>
              </template>
              <span v-else>已經沒有公司使用</span>
            </td>
            <td data-label="狀態">
              {{ c.status_label }}
              <span v-if="c.decided_at" class="pf-sub">{{ formatDateTime(c.decided_at) }}</span>
            </td>
            <td data-label="操作">
              <div v-if="c.can_decide" class="pf-actions">
                <button type="button" class="btn btn--sm btn--danger" :data-testid="`claim-release-${c.id}`" @click="open(c, 'release')">釋出</button>
                <button type="button" class="btn btn--sm btn--ghost" :data-testid="`claim-reject-${c.id}`" @click="open(c, 'reject')">駁回</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <Dialog :open="action !== null" :title="action === 'release' ? '釋出統一編號' : '駁回申請'" @close="close">
      <form :id="formId" class="pf-form" novalidate data-testid="claim-action-form" @submit.prevent="submit">
        <template v-if="target && action === 'release'">
          <p class="pf-warn" data-testid="claim-release-warning">
            釋出後，「{{ target.holder?.name ?? "原公司" }}」會暫停使用並在 90 天後刪除全部資料，無法復原；未付的帳單一併作廢。
            申請人可以用統一編號 {{ target.tax_id }} 建立公司。
          </p>
          <label class="field">
            <span class="field__label">再輸入一次統一編號確認</span>
            <input v-model="confirmTax" type="text" inputmode="numeric" maxlength="8" autocomplete="off" class="num" data-testid="claim-confirm-tax" />
          </label>
        </template>
        <p v-else-if="target" class="pf-lead">駁回 {{ target.claimant_email }} 對統一編號 {{ target.tax_id }} 的申請，並寄信通知對方。</p>
        <p v-if="error" class="pf-error" role="alert" data-testid="claim-action-error">{{ error }}</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--ghost" :disabled="busy" @click="close">取消</button>
        <button
          type="submit"
          class="btn"
          :class="action === 'release' ? 'btn--danger' : 'btn--primary'"
          :form="formId"
          :disabled="busy"
          data-testid="claim-action-submit"
        >
          {{ busy ? "處理中…" : action === "release" ? "釋出" : "駁回" }}
        </button>
      </template>
    </Dialog>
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
