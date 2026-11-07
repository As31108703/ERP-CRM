<script setup lang="ts">
import { ref } from "vue";
import { useRoute } from "vue-router";
import type { ItemOut } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { useMasterList } from "../../shared/production/useMasterList";
import ItemForm from "./ItemForm.vue";

const { can } = usePermissions();
const route = useRoute();
// 其他頁面（例如 MRP 缺預設供應商）以 `?q=商品編號` 連過來時，直接搜尋那項商品
const list = useMasterList<ItemOut>("/api/v1/inventory/items", { initialQuery: typeof route?.query.q === "string" ? route.query.q : "" });
const { items, loading, loadError, error, q, showArchived } = list;
const editing = ref<ItemOut | null>(null);
const creating = ref(false);
const writable = () => can("inventory:write");

function done(): void {
  editing.value = null;
  creating.value = false;
  void list.load();
}
</script>

<template>
  <div class="ppage" data-testid="page-items">
    <PageHead code="ITEMS" title="商品" lead="記下賣的、買的每一項商品。資料不會刪除，不再使用的商品可以封存。">
      <button v-if="writable()" type="button" class="btn btn--primary" data-testid="item-create" @click="((creating = true), (editing = null))">新增商品</button>
    </PageHead>
    <form class="ppage__inline" role="search" @submit.prevent="list.search()">
      <input v-model="q" type="search" maxlength="100" placeholder="搜尋編號、條碼或名稱" aria-label="搜尋商品" data-testid="item-search" />
      <button type="submit" class="btn">搜尋</button>
      <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已封存</label>
    </form>
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改商品" : "新增商品" }}</h2>
      <ItemForm :key="editing?.id ?? 'new'" :item="editing" @saved="done" @cancel="((creating = false), (editing = null))" />
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有商品{{ writable() ? "，按「新增商品」開始。" : "。" }}</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="item-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.code }} {{ r.name }} <span v-if="r.archived_at" class="badge badge--muted">已封存</span></span>
            <span class="ppage__meta"><template v-if="r.item_type_label">{{ r.item_type_label }} · </template>單位 {{ r.stock_unit }} · 售價 {{ formatCents(r.sale_price_minor) }}<template v-if="r.purchase_price_minor != null"> · 最近進價 {{ formatCents(r.purchase_price_minor) }}</template></span>
          </div>
          <div v-if="writable()" class="ppage__actions">
            <template v-if="r.archived_at">
              <button type="button" class="btn btn--sm" @click="list.setArchived(r, false)">還原</button>
            </template>
            <template v-else>
              <button type="button" class="btn btn--sm" :data-testid="`item-edit-${r.id}`" @click="((editing = r), (creating = false))">修改</button>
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
