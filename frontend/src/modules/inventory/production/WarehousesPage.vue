<script setup lang="ts">
import { reactive, ref } from "vue";
import type { WarehouseOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/inventory/warehouses";
const list = useMasterList<WarehouseOut>(API);
const { items, loading, loadError, error: listError } = list;
const editing = ref<WarehouseOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive<Record<string, string>>({});
const FIELDS = ["code","name","notes"];

function open(row: WarehouseOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  for (const k of FIELDS) v[k] = String(row ? ({ ...row, ...((row as unknown as { profile?: object }).profile ?? {}) } as Record<string, unknown>)[k] ?? "" : "");
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const body = buildBody();
  if (typeof body === "string") {
    error.value = body;
    return;
  }
  const row = editing.value;
  const res = row
    ? await store.run("PATCH", `${API}/${encodeURIComponent(row.id)}`, body, { localError: true, recordVersion: row.row_version })
    : await store.run("POST", API, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  close();
  await list.load();
}
function buildBody(): Record<string, string | null> | string {
  const b: Record<string, string | null> = {};
  for (const k of FIELDS) b[k] = v[k].trim() || null;
  if (!b.code || !b.name) return "請填寫倉庫編號與名稱。";
  return b;
}
</script>

<template>
  <div class="ppage" data-testid="page-warehouses">
    <PageHead code="WH" title="倉庫" lead="記下存放商品的倉庫。只有一個倉庫時，單據上不會出現倉庫欄位。">
      <button v-if="can('inventory:manage')" type="button" class="btn btn--primary" data-testid="warehouse-create" @click="open(null)">新增倉庫</button>
    </PageHead>
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改倉庫" : "新增倉庫" }}</h2>
      <form class="ppage__form" novalidate data-testid="warehouse-form" @submit.prevent="submit">

        <label class="field">
          <span class="field__label">倉庫編號 *</span>
          <input v-model="v.code" type="text" maxlength="20" data-testid="warehouse-field-code" />
        </label>
        <label class="field">
          <span class="field__label">倉庫名稱 *</span>
          <input v-model="v.name" type="text" maxlength="100" data-testid="warehouse-field-name" />
        </label>
        <label class="field">
          <span class="field__label">備註</span>
          <input v-model="v.notes" type="text" maxlength="500" data-testid="warehouse-field-notes" />
        </label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="warehouse-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="warehouse-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="listError" class="ppage__error" role="alert">{{ listError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有倉庫。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="warehouse-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.name }} <span v-if="r.archived_at" class="badge badge--muted">已封存</span></span>
            <span class="ppage__meta">{{ r.code }}{{ r.notes ? ` · ${r.notes}` : "" }}</span>
          </div>
          <div v-if="can('inventory:manage')" class="ppage__actions">
            <template v-if="r.archived_at">
              <button type="button" class="btn btn--sm" @click="list.setArchived(r, false)">還原</button>
            </template>
            <template v-else>
              <button type="button" class="btn btn--sm" :data-testid="`warehouse-edit-${r.id}`" @click="open(r)">修改</button>
              <button type="button" class="btn btn--sm btn--ghost" @click="list.setArchived(r, true)">封存</button>
            </template>
          </div>
        </li>
      </ul>
      <button v-if="list.cursor.value" type="button" class="btn ppage__more" :disabled="loading" @click="list.load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
