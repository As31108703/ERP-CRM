<script setup lang="ts">
import { reactive } from "vue";
import type { DocOut } from "../../../api/types";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { NOTES_FIELD } from "../../shared/production/docColumns";
import { fmtQty } from "../../shared/production/qty";

/** 盤點：手機上逐項大字輸入。輸入後只送 `counted_qty`（空白是尚未盤點，不產生差異）。 */
const cfg: DocConfig = {
  base: "/api/v1/inventory/counts",
  kind: "inv_count",
  title: "盤點單",
  path: "/erp/inventory/counts",
  writePermission: "inventory:write",
  headerFields: [
    { key: "warehouse_id", label: "盤點哪個倉庫", type: "warehouse", required: true, createOnly: true, always: true },
    { key: "category", label: "只盤這個分類（可不填）", type: "text", createOnly: true },
    NOTES_FIELD,
  ],
  columns: [],
  lines: "custom",
};

type Line = Record<string, unknown>;
const drafts = reactive<Record<string, string>>({});
const problems = reactive<Record<string, string>>({});

function shown(l: Line): string {
  const id = String(l.id);
  if (id in drafts) return drafts[id];
  return l.counted_qty === null || l.counted_qty === undefined ? "" : String(l.counted_qty);
}

async function commit(l: Line, patch: (b: unknown) => Promise<boolean>): Promise<void> {
  const id = String(l.id);
  const text = (drafts[id] ?? shown(l)).trim();
  delete problems[id];
  if (text !== "" && !/^\d+(\.\d{1,4})?$/.test(text)) {
    problems[id] = "請輸入數字（可以是 0，最多 4 位小數）。";
    return;
  }
  const ok = await patch({ lines: [{ id, counted_qty: text === "" ? null : text }] });
  if (ok) delete drafts[id];
}

function diff(l: Line): string | null {
  if (l.counted_qty === null || l.counted_qty === undefined) return null;
  const d = Math.round((Number(l.counted_qty) - Number(l.snapshot_qty ?? 0)) * 10000) / 10000;
  return d === 0 ? "沒有差異" : `${d > 0 ? "多" : "少"} ${fmtQty(String(Math.abs(d)))}`;
}
const label = (l: Line): string => [l.item_code, l.item_name].filter(Boolean).join(" ") || "商品";
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="建立盤點單時會記下當時的帳面數量。到現場逐項輸入實際數量，沒盤到的先空白。">
    <template #header-extra="{ doc }">
      <p v-if="doc && Number(doc.moves_since_snapshot ?? 0) > 0" class="ppage__error" role="status" data-testid="count-moves-warning">
        建立盤點單後，這個倉庫已有 {{ doc.moves_since_snapshot }} 筆進出貨。盤點期間最好不要進出貨，否則差異會算錯。
      </p>
    </template>
    <template #lines="{ doc, editable, patch, busy }">
      <ul v-if="doc" class="count-cards" data-testid="count-cards">
        <li v-for="(l, i) in (doc as DocOut).lines as Line[]" :key="String(l.id)" class="count-card" :data-testid="`count-card-${i}`">
          <strong class="count-card__name">{{ label(l) }}</strong>
          <span v-if="l.lot_no" class="count-card__book" data-testid="count-lot">批號 {{ l.lot_no }}</span>
          <span class="count-card__book">帳面 {{ fmtQty(String(l.snapshot_qty ?? "0")) }} {{ l.unit ?? "" }}</span>
          <input
            v-if="editable"
            :value="shown(l)"
            type="text"
            inputmode="decimal"
            class="count-card__input"
            placeholder="實際數量"
            :aria-label="`${label(l)} 實際數量`"
            :disabled="busy"
            :data-testid="`count-input-${i}`"
            @input="drafts[String(l.id)] = ($event.target as HTMLInputElement).value"
            @change="commit(l, patch)"
          />
          <span v-else class="count-card__book">實盤 {{ l.counted_qty === null || l.counted_qty === undefined ? "未盤" : fmtQty(String(l.counted_qty)) }}<template v-if="diff(l)">，{{ diff(l) }}</template></span>
          <span v-if="problems[String(l.id)]" class="ppage__error" role="alert">{{ problems[String(l.id)] }}</span>
          <span v-else-if="editable && diff(l)" class="ppage__meta">{{ diff(l) }}</span>
        </li>
      </ul>
    </template>
  </DocWorkbench>
</template>

<style scoped>
.count-cards { list-style: none; margin: 0; padding: 0; display: grid; gap: 12px; }
.count-card { display: grid; gap: 6px; padding: 14px; border: 1px solid var(--line); border-radius: var(--radius-sm); }
.count-card__name { font-size: 1.15rem; }
.count-card__book { color: var(--ink-dim); }
.count-card__input { font-size: 1.6rem; padding: 10px 12px; width: 100%; box-sizing: border-box; }
</style>
