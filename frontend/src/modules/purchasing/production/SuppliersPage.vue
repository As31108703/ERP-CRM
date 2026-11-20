<script setup lang="ts">
import { reactive, ref } from "vue";
import type { SupplierOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import TradeProfileFields from "../../shared/production/TradeProfileFields.vue";
import { emptyProfileForm, profileBody, profileToForm } from "../../shared/production/tradeProfile";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/purchasing/suppliers";
const list = useMasterList<SupplierOut>(API);
const { items, loading, loadError, error: listError, q, showArchived } = list;
const editing = ref<SupplierOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive({ name: "", phone: "", email: "", notes: "" });
const profile = ref(emptyProfileForm());
/** 付款方式的選項（`/erp/options` 的 `payment_terms`）。 */
const { options } = useErpOptions();

function open(row: SupplierOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.name = row?.name ?? "";
  v.phone = row?.phone ?? "";
  v.email = row?.email ?? "";
  v.notes = row?.notes ?? "";
  profile.value = profileToForm(row?.profile ?? null);
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  if (!v.name.trim()) {
    error.value = "請填寫供應商名稱。";
    return;
  }
  const p = profileBody(profile.value, { banks: true, code: true });
  if (typeof p === "string") {
    error.value = p;
    return;
  }
  if (editing.value && !editing.value.profile) {
    error.value = "這家供應商缺少交易資料，目前無法修改。請聯絡系統管理員處理。";
    return;
  }
  const body = { name: v.name.trim(), phone: v.phone.trim() || null, email: v.email.trim() || null, notes: v.notes.trim() || null, profile: p };
  const row = editing.value;
  // 修改時的紀錄版本是供應商（客戶管理紀錄）的 row_version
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
  <div class="ppage" data-testid="page-suppliers">
    <PageHead code="SUP" title="供應商" lead="記下進貨的供應商，統一編號與銀行帳號會幫你檢查有沒有填錯或重複。">
      <button v-if="can('purchasing:write')" type="button" class="btn btn--primary" data-testid="supplier-create" @click="open(null)">新增供應商</button>
    </PageHead>
    <form class="ppage__inline" role="search" @submit.prevent="list.search()">
      <input v-model="q" type="search" maxlength="100" placeholder="搜尋名稱、編號或統一編號" aria-label="搜尋供應商" />
      <button type="submit" class="btn">搜尋</button>
      <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已封存</label>
    </form>
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改供應商" : "新增供應商" }}</h2>
      <form class="ppage__form" novalidate data-testid="supplier-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">供應商名稱 *</span>
          <input v-model="v.name" type="text" maxlength="200" data-testid="supplier-field-name" />
        </label>
        <label class="field">
          <span class="field__label">電話</span>
          <input v-model="v.phone" type="text" maxlength="50" data-testid="supplier-field-phone" />
        </label>
        <label class="field">
          <span class="field__label">Email</span>
          <input v-model="v.email" type="text" maxlength="200" data-testid="supplier-field-email" />
        </label>
        <TradeProfileFields :form="profile" prefix="supplier" :terms="options.payment_terms" bank />
        <label class="field">
          <span class="field__label">備註</span>
          <textarea v-model="v.notes" rows="2" maxlength="2000" data-testid="supplier-field-notes" />
        </label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="supplier-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="supplier-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="listError" class="ppage__error" role="alert">{{ listError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有供應商。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="supplier-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.name }} <span v-if="r.archived_at" class="badge badge--muted">已封存</span></span>
            <span class="ppage__meta">{{ r.profile?.code ?? "" }}{{ r.profile?.tax_id ? ` · 統編 ${r.profile.tax_id}` : "" }}{{ r.phone ? ` · ${r.phone}` : "" }}</span>
          </div>
          <div v-if="can('purchasing:write')" class="ppage__actions">
            <template v-if="r.archived_at">
              <button type="button" class="btn btn--sm" @click="list.setArchived(r, false)">還原</button>
            </template>
            <template v-else>
              <button type="button" class="btn btn--sm" :data-testid="`supplier-edit-${r.id}`" @click="open(r)">修改</button>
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
