<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import type { BomListRow } from "../../../api/types";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { listDocs } from "../../shared/production/docApi";
import { statusText } from "../../shared/production/docStatus";
import { erpErrorMessage } from "../../shared/production/errors";
import { BOMS, itemLabel } from "./mfgApi";
import "../../shared/production/erp.css";

/** BOM 清單：每個主件的各版本與狀態（狀態名稱取自後端）；以游標載入更多。 */
const { can } = usePermissions();
const items = ref<BomListRow[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");

async function load(more = false): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const page = await listDocs<BomListRow>(BOMS, { limit: 50, cursor: more ? cursor.value : undefined });
    items.value = more ? [...items.value, ...page.items] : page.items;
    cursor.value = page.next_cursor;
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}
onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-mfg-boms">
    <PageHead code="BOM" title="BOM" lead="每個半成品、成品由哪些元件組成。同一個主件只有一個版本在使用中；工單建立時複製當時使用中的版本。">
      <RouterLink to="/erp/manufacturing/explode" class="btn">依數量展開</RouterLink>
      <RouterLink v-if="can('manufacturing:write')" to="/erp/manufacturing/boms/new" class="btn btn--primary" data-testid="bom-create">新增 BOM</RouterLink>
    </PageHead>
    <section class="ppage__section">
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loading && items.length === 0" class="ppage__empty">還沒有 BOM。</p>
      <ul class="ppage__list">
        <li v-for="b in items" :key="b.id" class="ppage__row" data-testid="bom-row">
          <RouterLink :to="`/erp/manufacturing/boms/${encodeURIComponent(b.id)}`" class="ppage__name">{{ itemLabel(b.item_code, b.item_name) || "（未命名主件）" }}</RouterLink>
          <span class="ppage__meta">第 {{ b.version }} 版 · {{ statusText(b) }}</span>
        </li>
      </ul>
      <button v-if="cursor" type="button" class="btn ppage__more" :disabled="loading" @click="load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
