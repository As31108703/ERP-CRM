<script setup lang="ts">
import { reactive, ref } from "vue";
import type { WarehouseOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/inventory/warehouses";
const list = useMasterList<WarehouseOut>(API, { paged: false });
const { items, loading, loadError, error: listError } = list;
const editing = ref<WarehouseOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive({ code: "", name: "", kind: "warehouse", nettable: true });
/** 倉庫種類的選項與名稱來自後端（`/erp/options` 的 `warehouse_kinds`），前端不另存名稱表。 */
const { options } = useErpOptions();
const kindLabel = (kind: string): string => options.value.warehouse_kinds.find((o) => o.value === kind)?.label ?? kind;

function open(row: WarehouseOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.code = row?.code ?? "";
  v.name = row?.name ?? "";
  v.kind = row?.kind ?? "warehouse";
  v.nettable = row?.nettable ?? true;
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  if (!v.name.trim()) {
    error.value = "請填寫倉庫名稱。";
    return;
  }
  const body: Record<string, unknown> = { name: v.name.trim(), nettable: v.nettable };
  if (v.code.trim()) body.code = v.code.trim();
  const row = editing.value;
  if (!row) body.kind = v.kind;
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
          <span class="field__label">倉庫名稱 *</span>
          <input v-model="v.name" type="text" maxlength="100" data-testid="warehouse-field-name" />
        </label>
        <label class="field">
          <span class="field__label">種類</span>
          <select v-model="v.kind" :disabled="editing !== null" data-testid="warehouse-field-kind">
            <option v-for="o in options.warehouse_kinds" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
          <span v-if="editing" class="field__hint">種類建立後不能更改。</span>
        </label>
        <label class="ppage__check"><input v-model="v.nettable" type="checkbox" /> 這個倉庫的庫存算入可賣數量</label>
        <details class="field">
          <summary>更多</summary>
          <label class="field">
            <span class="field__label">倉庫編號</span>
            <input v-model="v.code" type="text" maxlength="40" placeholder="不填由系統產生" data-testid="warehouse-field-code" />
          </label>
        </details>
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
            <span class="ppage__name">{{ r.name }}</span>
            <span class="ppage__meta">{{ r.code }} · {{ kindLabel(r.kind) }}{{ r.nettable ? "" : " · 庫存不算入可賣數量" }}</span>
          </div>
          <div v-if="can('inventory:manage')" class="ppage__actions">
            <button type="button" class="btn btn--sm" :data-testid="`warehouse-edit-${r.id}`" @click="open(r)">修改</button>
            <button type="button" class="btn btn--sm btn--ghost" @click="list.setArchived(r, true)">封存</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
