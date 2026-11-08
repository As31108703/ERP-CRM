<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { authErrorMessage } from "../../../lib/authErrors";
import { listDocs } from "./docApi";
import { statusText } from "./docStatus";
import { docPath } from "./routes";
import "./erp.css";

/** 單據清單（單號、日期、對象、狀態、金額）；以游標載入更多。 */
interface Summary { id: string; doc_no: string; doc_date: string; status: string; status_label?: string | null; party_name?: string | null; total?: number | null }
const props = defineProps<{ base: string; kind: string; params?: Record<string, string | undefined> }>();
/** 第一頁讀到時通知頁面（例如清單輸出的 `create_actions`，由頁面決定要不要顯示新增按鈕）。 */
const emit = defineEmits<{ loaded: [page: { items: Summary[]; next_cursor: string | null; create_actions?: { verb: string; label: string; to?: string | null }[] }] }>();

const items = ref<Summary[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");

async function load(more = false): Promise<void> {
  loading.value = true;
  error.value = "";
  try {
    const page = await listDocs<Summary>(props.base, { ...props.params, limit: 50, cursor: more ? cursor.value : undefined });
    items.value = more ? [...items.value, ...page.items] : page.items;
    cursor.value = page.next_cursor;
    if (!more) emit("loaded", page);
  } catch (err) {
    error.value = authErrorMessage(err);
  } finally {
    loading.value = false;
  }
}
onMounted(() => void load());
</script>

<template>
  <div>
    <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
    <p v-else-if="!loading && items.length === 0" class="ppage__empty">還沒有單據。</p>
    <ul class="ppage__list">
      <li v-for="d in items" :key="d.id" class="ppage__row" data-testid="doc-row">
        <RouterLink v-if="docPath(kind, d.id)" :to="docPath(kind, d.id)!" class="ppage__name">{{ d.doc_no }}</RouterLink>
        <span v-else class="ppage__name">{{ d.doc_no }}</span>
        <span class="ppage__meta">{{ d.doc_date }}<template v-if="d.party_name"> · {{ d.party_name }}</template> · {{ statusText(d) }}</span>
      </li>
    </ul>
    <button v-if="cursor" type="button" class="btn ppage__more" :disabled="loading" @click="load(true)">載入更多</button>
  </div>
</template>
