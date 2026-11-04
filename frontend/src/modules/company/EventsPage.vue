<script setup lang="ts">
import { onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { get } from "../../api/client";
import { formatCents, formatTwd } from "../../lib/twd";
import PageHead from "../shared/PageHead.vue";
import { erpErrorMessage } from "../shared/production/errors";
import { docPath } from "../shared/production/routes";

/**
 * 會計事件：後端把每一筆會影響帳務的事件依序記下，這裡原樣列出給會計對帳。
 * 事件型別顯示後端的原字串；金額單位依規則：欄位名以 `_minor` 結尾的是分（formatCents），其餘是元（formatTwd）。
 */
interface Ev { id: number; seq: number; event_type: string; occurred_on: string; doc_kind: string | null; doc_id: string | null; doc_no: string | null; payload: Record<string, unknown> }

const items = ref<Ev[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const error = ref("");
const eventType = ref("");

async function load(more = false): Promise<void> {
  loading.value = true;
  error.value = "";
  const p = new URLSearchParams({ limit: "50" });
  if (eventType.value.trim()) p.set("event_type", eventType.value.trim());
  if (more && cursor.value) p.set("cursor", cursor.value);
  try {
    const res = await get<{ items: Ev[]; next_cursor: string | null }>(`/api/v1/erp/events?${p.toString()}`);
    items.value = more ? [...items.value, ...res.items] : res.items;
    cursor.value = res.next_cursor;
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loading.value = false;
  }
}

/** 巢狀物件裡所有數字葉節點的合計（用在結算事件的銷貨成本，金額全部是分）。 */
function sumLeaves(v: unknown): number {
  if (typeof v === "number") return v;
  if (typeof v === "string" && v.trim() !== "" && !Number.isNaN(Number(v))) return Number(v);
  if (v && typeof v === "object") return Object.values(v as Record<string, unknown>).reduce<number>((n, x) => n + sumLeaves(x), 0);
  return 0;
}
/** 欄位名以 `_minor` 結尾的數字（分）合計，巢狀也算。 */
function sumMinor(v: unknown, key = ""): number {
  if (typeof v === "number") return key.endsWith("_minor") ? v : 0;
  if (v && typeof v === "object") return Object.entries(v as Record<string, unknown>).reduce((n, [k, x]) => n + sumMinor(x, k), 0);
  return 0;
}
function hasMinor(v: unknown, key = ""): boolean {
  if (typeof v === "number") return key.endsWith("_minor");
  return !!v && typeof v === "object" && Object.entries(v as Record<string, unknown>).some(([k, x]) => hasMinor(x, k));
}
const yuan = (n: number): string => (Number.isInteger(n) ? formatTwd(n) : `NT$ ${n.toFixed(2)}`);

/**
 * 金額摘要：結算事件列銷貨成本（分）；有 `total` 的用它（元）；否則加總 `_minor` 欄位（分）；
 * 門市銷售沒有 total，列付款方式合計（元）。沒有金額時為空字串。
 */
function amountText(e: Ev): string {
  const p = e.payload ?? {};
  if (e.event_type === "cost.period_closed" && p.cogs) return `銷貨成本 ${formatCents(sumLeaves(p.cogs))}`;
  const total = p.total;
  if (typeof total === "number" || (typeof total === "string" && total.trim() !== "" && !Number.isNaN(Number(total)))) return yuan(Number(total));
  if (hasMinor(p)) return formatCents(sumMinor(p));
  if (p.payments && typeof p.payments === "object") return yuan(sumLeaves(p.payments));
  return "";
}

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-events">
    <PageHead code="EVT" title="會計事件" lead="每一筆影響帳務的事件（出貨過帳、成本結算、門市銷售等）依發生順序列在這裡，只能查看，不能修改。" />
    <section class="ppage__section">
      <form class="ppage__inline" role="search" @submit.prevent="load()">
        <input v-model="eventType" type="search" maxlength="100" placeholder="事件型別，例如 cost.period_closed" aria-label="事件型別" data-testid="event-type-filter" />
        <button type="submit" class="btn">篩選</button>
      </form>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loading && items.length === 0" class="ppage__empty">沒有符合的事件。</p>
      <table v-if="items.length" class="erp-lines" data-testid="events-table">
        <thead><tr><th>序號</th><th>事件</th><th>單據日期</th><th>單號</th><th>金額</th></tr></thead>
        <tbody>
          <tr v-for="e in items" :key="e.id" data-testid="event-row">
            <td>{{ e.seq }}</td>
            <td data-testid="event-type">{{ e.event_type }}</td>
            <td>{{ e.occurred_on }}</td>
            <td><RouterLink v-if="e.doc_kind && e.doc_id && docPath(e.doc_kind, e.doc_id)" :to="docPath(e.doc_kind, e.doc_id)!" data-testid="event-doc">{{ e.doc_no }}</RouterLink><template v-else>{{ e.doc_no ?? "" }}</template></td>
            <td data-testid="event-amount">{{ amountText(e) }}</td>
          </tr>
        </tbody>
      </table>
      <button v-if="cursor" type="button" class="btn" :disabled="loading" @click="load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="./prod.css"></style>
