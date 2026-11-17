<script setup lang="ts">
import { computed } from "vue";
import { RouterLink } from "vue-router";
import type { ApiError } from "../../../../api/client";
import { erpErrorMessage } from "../../../shared/production/errors";
import { docPath } from "../../../shared/production/routes";
import { inAppPath as inApp, reasonLink } from "./links";

/**
 * 後端錯誤原文照登：後端的 `message` 已經是「發生什麼事、為什麼、怎麼修」，前端不另寫訊息對照表。
 * 文字經 `erpErrorMessage`：回應帶建議等待時間時補上「（約 N 秒後再試）」。
 * `detail.links: [{label, to}]` 與 `detail.reasons: [{text, link, kind}]` 逐一列出，有網址的可以點過去處理；
 * 原因只帶單據種類（`kind`）時和工作流程卡片一樣連到那種單據的清單頁（共用 `reasonLink`）。
 * 連結到業務單據時後端給 `{label, kind, id}`（不給網址），單據頁的網址照 `DOC_PATHS` 組出。
 */
const props = withDefaults(defineProps<{ error: ApiError | null; testid?: string }>(), { testid: "plain-error" });

interface Item {
  text: string;
  to: string | null;
}

function str(v: unknown): string | null {
  return typeof v === "string" && v.trim() ? v.trim() : null;
}


const message = computed(() => (props.error ? erpErrorMessage(props.error) : ""));

/** 業務單據的連結：`kind`（單據種類）與 `id` → 單據頁（沒登記的種類只顯示文字）。 */
function docLink(kind: unknown, id: unknown): string | null {
  const k = str(kind);
  const i = str(id);
  return k && i ? docPath(k, i) : null;
}

const items = computed<Item[]>(() => {
  const detail = props.error?.detail;
  if (!detail) return [];
  const out: Item[] = [];
  const links = detail.links;
  if (Array.isArray(links)) {
    for (const l of links as Record<string, unknown>[]) {
      const text = str(l?.label);
      if (text) out.push({ text, to: inApp(l.to) ?? docLink(l.kind, l.id) });
    }
  }
  const reasons = detail.reasons;
  if (Array.isArray(reasons)) {
    for (const r of reasons as Record<string, unknown>[]) {
      const text = str(r?.text);
      if (text) out.push({ text, to: reasonLink(r) });
    }
  }
  return out;
});
</script>

<template>
  <div v-if="error" class="acc-error" role="alert" :data-testid="testid">
    <p class="acc-error__msg" :data-testid="`${testid}-message`">{{ message }}</p>
    <ul v-if="items.length" class="acc-error__list">
      <li v-for="(it, i) in items" :key="i">
        <RouterLink v-if="it.to" :to="it.to" class="acc-error__link" :data-testid="`${testid}-link`">{{ it.text }}</RouterLink>
        <span v-else>{{ it.text }}</span>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.acc-error {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, var(--danger) 45%, transparent);
  border-radius: var(--radius-sm);
  background: color-mix(in srgb, var(--danger) 8%, transparent);
  color: var(--ink);
}
.acc-error__msg {
  margin: 0;
  overflow-wrap: anywhere;
}
.acc-error__list {
  margin: 0;
  padding-left: 1.2em;
  display: grid;
  gap: 4px;
}
.acc-error__link {
  color: var(--accent);
}
</style>
