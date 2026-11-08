<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { useRoute } from "vue-router";
import { get } from "../../../api/client";
import type { ExplodeNode, ExplodeResult } from "../../../api/types";
import { formatCents } from "../../../lib/twd";
import PageHead from "../../shared/PageHead.vue";
import ItemPicker from "../../shared/production/ItemPicker.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty, isQty } from "../../shared/production/qty";
import { explode, itemLabel } from "./mfgApi";
import "../../shared/production/erp.css";

/**
 * BOM 展開：選主件、輸入數量，依各層使用中的 BOM 算出每一階的用量（樹狀，可收合）與最底層材料的合計。
 * 成本只在後端有給（`estimated_*`，需要成本權限）時顯示；以最近進價暫估的標「暫估」。
 */
const route = useRoute();
const itemId = ref<string | null>(typeof route.query.item_id === "string" ? route.query.item_id : null);
const itemText = ref("");
const qty = ref(typeof route.query.qty === "string" && route.query.qty ? route.query.qty : "1");
const result = ref<ExplodeResult | null>(null);
const error = ref("");
const collapsed = ref(new Set<string>());
let seq = 0;
let timer: ReturnType<typeof setTimeout> | null = null;
const DEBOUNCE_MS = 250;

async function run(): Promise<void> {
  if (timer) clearTimeout(timer);
  timer = null;
  error.value = "";
  const q = qty.value.trim();
  if (!itemId.value) {
    result.value = null;
    return;
  }
  if (!isQty(q, true)) {
    error.value = "數量要是大於 0 的數字（最多 4 位小數）。";
    return;
  }
  const mine = ++seq;
  try {
    const res = await explode(itemId.value, q);
    if (mine === seq) result.value = res;
  } catch (err) {
    if (mine === seq) {
      result.value = null;
      error.value = erpErrorMessage(err);
    }
  }
}

function onQty(): void {
  if (timer) clearTimeout(timer);
  timer = setTimeout(() => void run(), DEBOUNCE_MS);
}

function onItem(picked: { id: string; text: string } | null): void {
  itemText.value = picked?.text ?? "";
  collapsed.value = new Set();
  void run();
}

interface Row { node: ExplodeNode; key: string; depth: number; hasChildren: boolean }
/** 依收合狀態攤平成可見的列（`key` 是從根算起的位置，同一個元件出現在不同父件下也分得開）。 */
const rows = computed<Row[]>(() => {
  const out: Row[] = [];
  const walk = (node: ExplodeNode, key: string, depth: number): void => {
    const kids = Array.isArray(node.children) ? node.children : [];
    out.push({ node, key, depth, hasChildren: kids.length > 0 });
    if (collapsed.value.has(key)) return;
    kids.forEach((c, i) => walk(c, `${key}.${i}`, depth + 1));
  };
  if (result.value?.root) walk(result.value.root, "0", 0);
  return out;
});

function toggle(key: string): void {
  const next = new Set(collapsed.value);
  if (next.has(key)) next.delete(key);
  else next.add(key);
  collapsed.value = next;
}

function anyNode(node: ExplodeNode | undefined, test: (n: ExplodeNode) => boolean): boolean {
  if (!node) return false;
  return test(node) || (node.children ?? []).some((c) => anyNode(c, test));
}
/** 後端只在有成本權限時輸出 `estimated_*` 鍵；沒有鍵就不顯示成本欄。 */
const nodeCost = computed(() => anyNode(result.value?.root, (n) => "estimated_unit_cost_minor" in n));
const totalCost = computed(() => (result.value?.totals ?? []).some((t) => "estimated_minor" in t));
const totalSum = computed(() => (result.value?.totals ?? []).reduce((s, t) => s + (typeof t.estimated_minor === "number" ? t.estimated_minor : 0), 0));
const missingCost = computed(() => (result.value?.totals ?? []).some((t) => t.estimated_minor === null));

function unitCost(n: ExplodeNode): string {
  if (typeof n.estimated_unit_cost_minor !== "number") return "尚無成本";
  const text = `${formatCents(n.estimated_unit_cost_minor)} / ${n.unit}`;
  return n.estimated_source === "purchase_price" ? `${text}（暫估）` : text;
}

onMounted(async () => {
  if (!itemId.value) return;
  try {
    const item = await get<{ code?: string; name?: string }>(`/api/v1/inventory/items/${encodeURIComponent(itemId.value)}`);
    itemText.value = itemLabel(item.code, item.name);
  } catch {
    /* 讀不到商品名稱時只顯示展開結果 */
  }
  await run();
});
onBeforeUnmount(() => {
  if (timer) clearTimeout(timer);
});
</script>

<template>
  <div class="ppage" data-testid="page-mfg-explode">
    <PageHead code="BOM" title="BOM 展開" lead="輸入要做的數量，算出每一階需要的半成品與材料。沒有啟用 BOM 的元件視為最底層材料。" />
    <section class="ppage__section">
      <form class="ppage__form" novalidate @submit.prevent="run">
        <label class="field">
          <span class="field__label">主件</span>
          <ItemPicker v-model="itemId" label="主件" :text="itemText" @select="onItem" />
        </label>
        <label class="field">
          <span class="field__label">數量</span>
          <input v-model="qty" type="text" inputmode="decimal" data-testid="explode-qty" @input="onQty" />
        </label>
      </form>
      <p v-if="error" class="ppage__error" role="alert" data-testid="explode-error">{{ error }}</p>
    </section>
    <section v-if="result" class="ppage__section">
      <h2 class="ppage__section-title">各階用量</h2>
      <div class="erp-scroll">
        <table class="erp-lines" data-testid="explode-tree">
          <thead>
            <tr>
              <th>品項</th>
              <th>用量</th>
              <th>BOM 版本</th>
              <th v-if="nodeCost" data-testid="explode-cost-head">預估單位成本</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in rows" :key="r.key" data-testid="explode-node">
              <td :style="{ paddingLeft: `${r.depth * 20 + 4}px` }">
                <button
                  v-if="r.hasChildren"
                  type="button"
                  class="btn btn--sm btn--ghost"
                  :aria-expanded="!collapsed.has(r.key)"
                  :aria-label="collapsed.has(r.key) ? `展開 ${r.node.name}` : `收合 ${r.node.name}`"
                  :data-testid="`explode-toggle-${r.node.code}`"
                  @click="toggle(r.key)"
                >{{ collapsed.has(r.key) ? "▸" : "▾" }}</button>
                {{ r.node.code }} {{ r.node.name }}
              </td>
              <td class="num">{{ fmtQty(String(r.node.qty)) }} {{ r.node.unit }}</td>
              <td>{{ r.node.bom_version ? `第 ${r.node.bom_version} 版` : "—" }}</td>
              <td v-if="nodeCost" :data-testid="`explode-cost-${r.node.code}`">{{ unitCost(r.node) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <h2 class="ppage__section-title">材料合計</h2>
      <div class="erp-scroll">
        <table class="erp-lines" data-testid="explode-totals">
          <thead>
            <tr>
              <th>材料</th>
              <th>合計用量</th>
              <th v-if="totalCost" data-testid="explode-total-cost-head">預估金額</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="t in result.totals" :key="t.item_id">
              <td>{{ t.code }} {{ t.name }}</td>
              <td class="num">{{ fmtQty(String(t.qty)) }} {{ t.unit }}</td>
              <td v-if="totalCost">{{ typeof t.estimated_minor === "number" ? formatCents(t.estimated_minor) : "尚無成本" }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="totalCost" class="ppage__meta" data-testid="explode-cost-sum">
        預估材料成本 {{ formatCents(totalSum) }}<template v-if="missingCost">（部分材料尚無成本，未計入）</template>
      </p>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
