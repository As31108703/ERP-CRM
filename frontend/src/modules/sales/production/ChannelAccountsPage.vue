<script setup lang="ts">
import { reactive, ref } from "vue";
import type { ChannelAccountOut, ChannelKind } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/sales/channel-accounts";
const list = useMasterList<ChannelAccountOut>(API, { paged: false });
const { items, loading, loadError, error: listError } = list;
const editing = ref<ChannelAccountOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive<{ kind: ChannelKind; display_name: string; external_shop_id: string }>({ kind: "shopee", display_name: "", external_shop_id: "" });
const KINDS: Record<ChannelKind, string> = {
  shopee: "蝦皮購物",
  momo_supplier: "momo 供應商",
  momo_store: "momo 店家",
  pchome_24h: "PChome 24h",
  website: "自家官網",
};

function open(row: ChannelAccountOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.kind = row?.kind ?? "shopee";
  v.display_name = row?.display_name ?? "";
  v.external_shop_id = row?.external_shop_id ?? "";
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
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
            <option v-for="(label, k) in KINDS" :key="k" :value="k">{{ label }}</option>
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
            <span class="ppage__meta">{{ KINDS[r.kind] ?? r.kind }}{{ r.external_shop_id ? ` · ${r.external_shop_id}` : "" }}</span>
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
