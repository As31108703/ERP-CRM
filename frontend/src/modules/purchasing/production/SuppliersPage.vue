<script setup lang="ts">
import { reactive, ref } from "vue";
import type { SupplierOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/purchasing/suppliers";
const list = useMasterList<SupplierOut>(API);
const { items, loading, loadError, error: listError } = list;
const editing = ref<SupplierOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive<Record<string, string>>({});
const FIELDS = ["name","phone","email","notes","tax_id","bank_account","payment_terms_days","address"];

function open(row: SupplierOut | null): void {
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
const PROFILE = ["tax_id", "bank_account", "payment_terms_days", "address"];
function buildBody(): Record<string, unknown> | string {
  if (!v.name.trim()) return "請填寫供應商名稱。";
  const profile: Record<string, string | number | null> = {};
  for (const k of PROFILE) {
    const t = v[k].trim();
    if (k === "payment_terms_days") {
      if (t && !/^\d{1,3}$/.test(t)) return "付款天數請填整數。";
      profile[k] = t ? Number(t) : null;
    } else profile[k] = t || null;
  }
  const b: Record<string, unknown> = { profile };
  for (const k of ["name", "phone", "email", "notes"]) b[k] = v[k].trim() || null;
  return b;
}
</script>

<template>
  <div class="ppage" data-testid="page-suppliers">
    <PageHead code="SUP" title="供應商" lead="記下進貨的供應商，統一編號與銀行帳號會幫你檢查有沒有填錯或重複。">
      <button v-if="can('purchasing:write')" type="button" class="btn btn--primary" data-testid="supplier-create" @click="open(null)">新增供應商</button>
    </PageHead>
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
        <label class="field">
          <span class="field__label">統一編號</span>
          <input v-model="v.tax_id" type="text" maxlength="8" data-testid="supplier-field-tax_id" />
        </label>
        <label class="field">
          <span class="field__label">銀行帳號</span>
          <input v-model="v.bank_account" type="text" maxlength="40" data-testid="supplier-field-bank_account" />
        </label>
        <label class="field">
          <span class="field__label">付款天數</span>
          <input v-model="v.payment_terms_days" type="text" maxlength="3" inputmode="numeric" data-testid="supplier-field-payment_terms_days" />
        </label>
        <label class="field">
          <span class="field__label">地址</span>
          <input v-model="v.address" type="text" maxlength="200" data-testid="supplier-field-address" />
        </label>
        <label class="field">
          <span class="field__label">備註</span>
          <input v-model="v.notes" type="text" maxlength="2000" data-testid="supplier-field-notes" />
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
            <span class="ppage__meta">{{ [r.phone, r.email].filter(Boolean).join(" · ") || "尚未填寫聯絡方式" }}{{ r.profile?.tax_id ? ` · 統編 ${r.profile.tax_id}` : "" }}</span>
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
