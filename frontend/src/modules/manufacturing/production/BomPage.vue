<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { RouterLink, useRoute, useRouter } from "vue-router";
import { ApiError } from "../../../api/client";
import type { BomOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { getDoc } from "../../shared/production/docApi";
import { statusText } from "../../shared/production/docStatus";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty, isQty } from "../../shared/production/qty";
import ComponentLines from "./ComponentLines.vue";
import { type ComponentColumn, type ComponentRow, blankComponent, componentBody, resolveComponents, rowsKey } from "./componentLines";
import { BOMS, bomVerb, itemLabel } from "./mfgApi";
import "../../shared/production/erp.css";

/**
 * BOM（物料清單）：主件、基準數量與元件明細。只有草稿可以修改；啟用過的版本明細唯讀，
 * 要改請「複製成新版本」。動作按鈕取自後端（`next_action`、`secondary_actions`，已依身分過濾），
 * 錯誤一律顯示後端訊息；形成循環時另以 `detail.path` 畫出循環路徑。
 */
const COLUMNS: ComponentColumn[] = [
  { key: "qty", label: "用量", kind: "qty" },
  { key: "scrap_pct", label: "損耗率（%）", kind: "pct" },
  { key: "notes", label: "備註", kind: "text" },
];

const route = useRoute();
const router = useRouter();
const store = useWorkspaceStore();
const { can } = usePermissions();

const bomId = computed(() => String(route.params.id ?? ""));
const isNew = computed(() => bomId.value === "new");
const bom = ref<BomOut | null>(null);
const loadError = ref("");
const error = ref("");
const cyclePath = ref<string[]>([]);
const itemId = ref<string | null>(null);
const baseQty = ref("1");
const notes = ref("");
const rows = ref<ComponentRow[]>([blankComponent(COLUMNS)]);
const snapshot = ref("");
const inflight = ref(0);
let seq = 0;

const busy = computed(() => store.busy || inflight.value > 0);
const canWrite = computed(() => can("manufacturing:write"));
const editable = computed(() => canWrite.value && (isNew.value || bom.value?.status === "draft"));
const current = (): string => JSON.stringify([itemId.value, baseQty.value, notes.value, rowsKey(rows.value)]);
const dirty = computed(() => snapshot.value !== current());
const title = computed(() => (bom.value ? `${itemLabel(bom.value.item_code, bom.value.item_name)}（第 ${bom.value.version} 版）` : "新增 BOM"));
const secondary = computed(() => (bom.value?.secondary_actions ?? []).filter((a) => a && a.verb !== bom.value?.next_action?.verb));

function toRows(b: BomOut): ComponentRow[] {
  const list = (b.lines ?? []).map((l) => {
    const row = blankComponent(COLUMNS);
    row.item_id = l.component_item_id;
    row.text = itemLabel(l.code, l.name);
    row.values = { qty: fmtQty(String(l.qty ?? "")), scrap_pct: fmtQty(String(l.scrap_pct ?? "")), notes: l.notes ?? "" };
    row.backflush = l.backflush !== false;
    return row;
  });
  return list.length ? list : [blankComponent(COLUMNS)];
}

async function load(keepError = false): Promise<void> {
  const mine = ++seq;
  loadError.value = "";
  if (!keepError) {
    error.value = "";
    cyclePath.value = [];
  }
  if (isNew.value) {
    bom.value = null;
    itemId.value = null;
    baseQty.value = "1";
    notes.value = "";
    rows.value = [blankComponent(COLUMNS)];
    snapshot.value = current();
    return;
  }
  try {
    const b = await getDoc<BomOut>(BOMS, bomId.value);
    if (mine !== seq) return;
    bom.value = b;
    itemId.value = b.item_id;
    baseQty.value = fmtQty(String(b.base_qty ?? "1"));
    notes.value = b.notes ?? "";
    rows.value = toRows(b);
    snapshot.value = current();
  } catch (err) {
    if (mine === seq) {
      bom.value = null;
      loadError.value = erpErrorMessage(err);
    }
  }
}
watch(bomId, () => void load(), { immediate: true });

function fail(): void {
  const e = store.lastError;
  error.value = e ? erpErrorMessage(e) : store.error;
  const path = e instanceof ApiError && e.code === "bom_cycle" ? e.detail?.path : null;
  cyclePath.value = Array.isArray(path) ? path.map((p: { code?: unknown; name?: unknown }) => itemLabel(p?.code, p?.name)) : [];
}

async function save(): Promise<boolean> {
  error.value = "";
  cyclePath.value = [];
  if (isNew.value && !itemId.value) {
    error.value = "請先選擇主件。";
    return false;
  }
  if (!isQty(baseQty.value.trim(), true)) {
    error.value = "「基準數量」要是大於 0 的數字（最多 4 位小數）。";
    return false;
  }
  const resolved = await resolveComponents(rows.value);
  if (typeof resolved === "string") {
    error.value = resolved;
    return false;
  }
  rows.value = resolved;
  const lines = componentBody(resolved, COLUMNS, "component_item_id");
  if (typeof lines === "string") {
    error.value = lines;
    return false;
  }
  if (!lines.length) {
    error.value = "請至少填一項元件。";
    return false;
  }
  const body: Record<string, unknown> = { base_qty: baseQty.value.trim(), notes: notes.value.trim() || null, lines };
  if (isNew.value) {
    const res = await store.run<{ result: string | null }>("POST", BOMS, { item_id: itemId.value, ...body }, { localError: true });
    if (!res?.result) {
      fail();
      return false;
    }
    await router.push(`/erp/manufacturing/boms/${encodeURIComponent(res.result)}`);
    return true;
  }
  const res = await store.run<{ result: string | null }>("PATCH", `${BOMS}/${encodeURIComponent(bomId.value)}`, body, { localError: true, recordVersion: bom.value?.row_version });
  if (res === null) {
    fail();
    return false;
  }
  await load();
  return true;
}

async function runVerb(verb: string): Promise<void> {
  if (!bom.value) return;
  if (editable.value && dirty.value && !(await save())) return;
  if (!bom.value) return;
  const result = await bomVerb(bom.value.id, verb as "activate" | "deactivate" | "copy", bom.value.row_version);
  if (result === null) {
    fail();
    await load(true);
    return;
  }
  if (result !== bom.value.id) {
    await router.push(`/erp/manufacturing/boms/${encodeURIComponent(result)}`);
    return;
  }
  await load();
}

async function act(fn: () => Promise<unknown>): Promise<void> {
  if (busy.value) return;
  inflight.value += 1;
  try {
    await fn();
  } finally {
    inflight.value -= 1;
  }
}
const doSave = (): Promise<void> => act(save);
const doVerb = (verb: string): Promise<void> => act(() => runVerb(verb));
</script>

<template>
  <div class="ppage" data-testid="page-mfg-bom">
    <PageHead code="BOM" :title="title" lead="主件由哪些元件組成、各要多少。草稿可以修改；啟用後要改，請複製成新版本，改好再啟用。">
      <RouterLink v-if="bom" :to="{ path: '/erp/manufacturing/explode', query: { item_id: bom.item_id } }" class="btn" data-testid="bom-explode">依數量展開</RouterLink>
    </PageHead>
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <section v-else-if="bom || isNew" class="ppage__section erp-doc">
      <header class="erp-doc__head">
        <span v-if="bom" class="badge" data-testid="bom-status">{{ statusText(bom) }}</span>
      </header>
      <form class="ppage__form" novalidate @submit.prevent="doSave">
        <label v-if="isNew" class="field">
          <span class="field__label">主件 *</span>
          <ItemPicker v-model="itemId" label="主件" />
          <span class="field__hint">只有半成品或成品可以建立 BOM。</span>
        </label>
        <label class="field">
          <span class="field__label">基準數量 *</span>
          <input v-model="baseQty" type="text" inputmode="decimal" :disabled="!editable" data-testid="bom-base-qty" />
          <span class="field__hint">下面的用量是做出這個數量的主件所需。</span>
        </label>
        <label class="field">
          <span class="field__label">備註</span>
          <input v-model="notes" type="text" maxlength="200" :disabled="!editable" data-testid="bom-notes" />
        </label>
      </form>
      <ComponentLines v-if="editable" v-model="rows" :columns="COLUMNS" prefix="bom-line" />
      <div class="erp-scroll" v-else>
        <table class="erp-lines" data-testid="bom-lines">
          <thead>
            <tr>
              <th>元件</th>
              <th>用量</th>
              <th>損耗率</th>
              <th>倒扣料</th>
              <th>備註</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="l in bom?.lines ?? []" :key="l.id ?? l.component_item_id">
              <td>{{ itemLabel(l.code, l.name) }}</td>
              <td>{{ fmtQty(String(l.qty)) }} {{ l.unit ?? "" }}</td>
              <td>{{ fmtQty(String(l.scrap_pct ?? "0")) }}%</td>
              <td>{{ l.backflush ? "是" : "否" }}</td>
              <td>{{ l.notes ?? "" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="cyclePath.length" class="erp-void" role="alert">
        <span>循環路徑：</span><strong data-testid="bom-cycle">{{ cyclePath.join(" → ") }}</strong>
      </p>
      <p v-if="error" class="ppage__error" role="alert" data-testid="bom-error">{{ error }}</p>
      <div class="ppage__actions">
        <button v-if="editable" type="button" class="btn" :disabled="busy" data-testid="bom-save" @click="doSave">儲存</button>
        <button v-for="a in secondary" :key="a.verb" type="button" class="btn" :disabled="busy" :data-testid="`bom-verb-${a.verb}`" @click="doVerb(a.verb)">{{ a.label }}</button>
      </div>
      <footer v-if="bom?.next_action" class="erp-doc__foot">
        <button type="button" class="btn btn--primary" :disabled="busy" data-testid="bom-primary" @click="doVerb(bom.next_action.verb)">{{ bom.next_action.label }}</button>
      </footer>
    </section>
    <p v-else class="ppage__meta">讀取中…</p>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
