<script setup lang="ts">
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, QTY_COLUMN } from "../../shared/production/docColumns";

const cfg: DocConfig = {
  base: "/api/v1/inventory/adjustments",
  kind: "inv_adjust",
  title: "庫存調整單",
  path: "/erp/inventory/adjustments",
  writePermission: "inventory:manage",
  headerFields: [
    DATE_FIELD,
    {
      key: "reason",
      label: "原因",
      type: "select",
      required: true,
      options: [
        { value: "scrap", label: "報廢" },
        { value: "sample", label: "樣品或試用" },
        { value: "other", label: "其他" },
      ],
      hint: "報廢與樣品只能減少庫存。",
    },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN],
  keepKeys: ["direction"],
  lineDefaults: { direction: "out" },
  allowFraction: true,
};

type Row = Record<string, unknown>;
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="處理報廢、樣品與其他需要直接增減庫存的情況。盤點的差異請用盤點單。">
    <template #after-lines="{ lines, setLine, editable, form }">
      <ul v-if="editable" class="ppage__list" data-testid="adjust-directions">
        <li v-for="(l, i) in (lines as Row[])" :key="String(l.key)" class="ppage__row">
          <span class="ppage__name">{{ l.text || `第 ${i + 1} 列` }}</span>
          <select :value="(l.direction as string) ?? 'out'" :data-testid="`line-direction-${i}`" aria-label="增加或減少" @change="setLine(i, { direction: ($event.target as HTMLSelectElement).value })">
            <option value="out">減少庫存</option>
            <option value="in" :disabled="form.reason === 'scrap' || form.reason === 'sample'">增加庫存</option>
          </select>
        </li>
      </ul>
    </template>
  </DocWorkbench>
</template>
