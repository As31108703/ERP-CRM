<script setup lang="ts">
import { reactive, ref } from "vue";
import type { ChannelAccountOut, ChannelKind } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useErpFlags } from "../../shared/production/useErpFlags";
import { useErpOptions } from "../../shared/production/useErpOptions";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/sales/channel-accounts";
const list = useMasterList<ChannelAccountOut>(API, { paged: false });
const { items, loading, loadError, error: listError } = list;
const editing = ref<ChannelAccountOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive<{ kind: ChannelKind | ""; display_name: string; external_shop_id: string; default_warehouse_id: string }>({ kind: "", display_name: "", external_shop_id: "", default_warehouse_id: "" });
/** 通路種類的選項與名稱來自後端（`/api/v1/erp/options`）；已存的帳號用輸出的 `kind_label`。 */
const { options } = useErpOptions();
const flags = useErpFlags();
const warehouseName = (id: string | null): string => flags.warehouses.value.find((w) => w.id === id)?.name ?? "";

function open(row: ChannelAccountOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.kind = row?.kind ?? (options.value.channel_kinds[0]?.value as ChannelKind | undefined) ?? "";
  v.display_name = row?.display_name ?? "";
  v.external_shop_id = row?.external_shop_id ?? "";
  v.default_warehouse_id = row?.default_warehouse_id ?? "";
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  if (!editing.value && !v.kind) {
    error.value = "請選擇通路。";
    return;
  }
  if (!v.display_name.trim()) {
    error.value = "請填寫帳號名稱。";
    return;
  }
  const shop = v.external_shop_id.trim();
  if (v.kind !== "website" && !shop) {
    error.value = "請填這個通路的店鋪編號。";
    return;
  }
  const body: Record<string, unknown> = { display_name: v.display_name.trim(), external_shop_id: shop || null };
  const row = editing.value;
  if (!row) body.kind = v.kind;
  // 出貨倉只在新增或有改動時送出（清空送 null）：原本的倉庫之後被封存時，改名稱等其他欄位不會失敗
  if (row ? v.default_warehouse_id !== (row.default_warehouse_id ?? "") : v.default_warehouse_id) body.default_warehouse_id = v.default_warehouse_id || null;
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
  <div class="ppage" data-testid="page-channel-accounts">
    <PageHead code="CH" title="通路帳號" lead="記下網路商店或平台的帳號，之後的訂單可以標示是從哪裡來的。">
      <button v-if="can('sales:write')" type="button" class="btn btn--primary" data-testid="channel-create" @click="open(null)">新增通路帳號</button>
    </PageHead>
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改通路帳號" : "新增通路帳號" }}</h2>
      <form class="ppage__form" novalidate data-testid="channel-form" @submit.prevent="submit">
        <label class="field">
          <span class="field__label">通路</span>
          <select v-model="v.kind" :disabled="editing !== null" data-testid="channel-field-kind">
            <option v-if="!v.kind" value="">（請選擇）</option>
            <option v-if="editing && !options.channel_kinds.some((o) => o.value === editing!.kind)" :value="editing.kind">{{ editing.kind_label ?? editing.kind }}</option>
            <option v-for="o in options.channel_kinds" :key="o.value" :value="o.value">{{ o.label }}</option>
          </select>
          <span v-if="editing" class="field__hint">通路建立後不能更改。</span>
        </label>
        <label class="field">
          <span class="field__label">帳號名稱 *</span>
          <input v-model="v.display_name" type="text" maxlength="100" data-testid="channel-field-display_name" />
        </label>
        <label class="field">
          <span class="field__label">店鋪編號{{ v.kind === "website" ? "" : " *" }}</span>
          <input v-model="v.external_shop_id" type="text" maxlength="100" data-testid="channel-field-external_shop_id" />
          <span class="field__hint">平台後台看得到的賣場或店鋪編號；同一個賣場不能重複建立。</span>
        </label>
        <label class="field">
          <span class="field__label">出貨倉庫</span>
          <select v-model="v.default_warehouse_id" data-testid="channel-field-default_warehouse_id">
            <option value="">（用公司的預設倉庫）</option>
            <option v-for="w in flags.warehouses.value" :key="w.id" :value="w.id">{{ w.name }}</option>
          </select>
          <span class="field__hint">這個通路的訂單預設從哪個倉庫出貨。</span>
        </label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="channel-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="channel-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="listError" class="ppage__error" role="alert">{{ listError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有通路帳號。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="channel-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.display_name }}</span>
            <span class="ppage__meta">{{ r.kind_label ?? "" }}{{ r.external_shop_id ? ` · ${r.external_shop_id}` : "" }}<template v-if="r.default_warehouse_id && warehouseName(r.default_warehouse_id)"> · 出貨倉 {{ warehouseName(r.default_warehouse_id) }}</template></span>
          </div>
          <div v-if="can('sales:write')" class="ppage__actions">
            <button type="button" class="btn btn--sm" :data-testid="`channel-edit-${r.id}`" @click="open(r)">修改</button>
            <button type="button" class="btn btn--sm btn--ghost" @click="list.setArchived(r, true)">封存</button>
          </div>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
