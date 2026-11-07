<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError, get } from "../../../api/client";
import type { MrpLine, MrpRun } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { fmtQty } from "../../shared/production/qty";
import { docPath } from "../../shared/production/routes";
import "../../shared/production/erp.css";
import { MRP_RUNS, itemLabel } from "./mfgApi";

/**
 * 物料需求規劃（MRP）：按「計算」才算一次，結果分成「要買什麼」與「要做什麼」兩張卡片。
 * 每列的說明（`reason`）是後端寫好的白話句子，照原文顯示；勾選後「一鍵轉單」建立採購單或工單草稿。
 */
const store = useWorkspaceStore();
const { can } = usePermissions();
const canWrite = computed(() => can("manufacturing:write"));

const run = ref<MrpRun | null>(null);
const loaded = ref(false);
const loadError = ref("");
const error = ref("");
const done = ref<{ id: string; kind: string } | null>(null);
const picked = ref<Set<string>>(new Set());
/** 轉單時後端說缺預設供應商的商品（`supplier_required` 的 `detail.items`）。 */
const missingSupplier = ref<Set<string>>(new Set());

/** 「要做什麼」收自製與委外；其他（日後新增、這一版不認得的）種類另列一張卡片，不能勾選轉單。 */
const MAKE_KINDS = new Set(["make", "subcontract"]);
const known = (l: MrpLine): boolean => l.kind === "buy" || MAKE_KINDS.has(l.kind);
const buyLines = computed(() => (run.value?.lines ?? []).filter((l) => l.kind === "buy"));
const makeLines = computed(() => (run.value?.lines ?? []).filter((l) => MAKE_KINDS.has(l.kind)));
const otherLines = computed(() => (run.value?.lines ?? []).filter((l) => !known(l)));
const cards = computed(() => [
  { key: "buy", title: "要買什麼", empty: "沒有需要採購的商品。", lines: buyLines.value },
  { key: "make", title: "要做什麼", empty: "沒有需要生產或委外的商品。", lines: makeLines.value },
  ...(otherLines.value.length ? [{ key: "other", title: "其他建議（這個畫面還不能轉單）", empty: "", lines: otherLines.value }] : []),
]);
/** 可以勾選轉單的列：認得的種類、還沒轉過。 */
const pickable = computed(() => (run.value?.lines ?? []).filter((l) => known(l) && !l.converted));
const pickedCount = computed(() => picked.value.size);

const runAt = (s: string): string => {
  const d = new Date(s);
  return Number.isNaN(d.getTime()) ? s : d.toLocaleString("zh-TW", { hour12: false });
};
const draftsText = (l: MrpLine): string => `已有草稿 ${l.drafts.map((d) => d.doc_no).join("、")}，下達或確認後才會計入`;

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const res = await get<{ run: MrpRun | null }>(`${MRP_RUNS}/latest`);
    run.value = res.run;
    const ids = new Set((res.run?.lines ?? []).filter((l) => !l.converted).map((l) => l.id));
    picked.value = new Set([...picked.value].filter((id) => ids.has(id)));
  } catch (err) {
    loadError.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

async function calculate(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  done.value = null;
  missingSupplier.value = new Set();
  const res = await store.run("POST", MRP_RUNS, {}, { localError: true });
  if (res === null) {
    error.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  picked.value = new Set();
  await load();
}

/** 全選（所有可以轉單的列）；已全選時改為全部取消。 */
function pickAll(): void {
  const all = pickable.value.map((l) => l.id);
  picked.value = all.length && all.every((id) => picked.value.has(id)) ? new Set() : new Set(all);
}

function toggle(l: MrpLine, on: boolean): void {
  const next = new Set(picked.value);
  if (on && !l.converted && known(l)) next.add(l.id);
  else next.delete(l.id);
  picked.value = next;
}

async function convert(): Promise<void> {
  const r = run.value;
  if (!r || store.busy) return;
  error.value = "";
  done.value = null;
  missingSupplier.value = new Set();
  const lineIds = (r.lines ?? []).filter((l) => picked.value.has(l.id) && !l.converted).map((l) => l.id);
  if (!lineIds.length) {
    error.value = "請先勾選要轉單的建議。";
    return;
  }
  const res = await store.run<{ result: string | null }>("POST", `${MRP_RUNS}/${encodeURIComponent(r.id)}/convert`, { line_ids: lineIds }, { localError: true });
  if (res === null) {
    const err = store.lastError;
    // 後端訊息原文顯示（已列出商品名稱）；`detail.items` 只用來標出是哪幾列
    if (err instanceof ApiError && err.code === "supplier_required") {
      const raw = err.detail?.items;
      const items = Array.isArray(raw) ? (raw as { item_id?: string }[]) : [];
      missingSupplier.value = new Set(items.map((i) => String(i.item_id ?? "")));
    }
    error.value = err ? erpErrorMessage(err) : store.error;
    if (err instanceof ApiError && (err.code === "mrp_run_stale" || err.code === "mrp_line_converted")) await load();
    return;
  }
  const first = (r.lines ?? []).find((l) => l.id === lineIds[0]);
  picked.value = new Set();
  await load();
  const converted = run.value?.lines.find((l) => l.id === first?.id)?.converted;
  done.value = converted ? { id: converted.id, kind: converted.kind } : null;
}

onMounted(() => void load());
</script>

<template>
  <div class="ppage" data-testid="page-mrp">
    <PageHead code="MRP" title="物料需求規劃" lead="依訂單、工單、庫存與在途數量，算出要買什麼、要做什麼，以及最晚哪天要下單。" />
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <div class="ppage__actions">
        <button v-if="canWrite" type="button" class="btn btn--primary" :disabled="store.busy" data-testid="mrp-run" @click="calculate">計算</button>
        <span v-if="run" class="ppage__meta" data-testid="mrp-run-at">上次計算：{{ runAt(run.run_at) }}<template v-if="run.run_by_name">（{{ run.run_by_name }}）</template></span>
      </div>
      <p v-if="run?.stale" class="erp-void" role="status" data-testid="mrp-stale">庫存或訂單在計算後有變動，建議重新計算。</p>
      <p v-if="loaded && !run && !loadError" class="ppage__empty" data-testid="mrp-empty">{{ canWrite ? "還沒有計算過。按「計算」看看要買什麼、要做什麼。" : "還沒有人計算過。請有生產權限的同事按「計算」後再來查看。" }}</p>
    </section>

    <template v-if="run">
      <section v-for="c in cards" :key="c.key" class="ppage__section" :data-testid="`mrp-card-${c.key}`">
        <h2 class="ppage__section-title">{{ c.title }}</h2>
        <p v-if="!c.lines.length" class="ppage__empty">{{ c.empty }}</p>
        <ul v-else class="ppage__list">
          <li
            v-for="l in c.lines"
            :key="l.id"
            class="ppage__row mrp-row"
            :class="{ 'mrp-row--bad': missingSupplier.has(l.item_id) }"
            :data-testid="`mrp-line-${l.id}`"
          >
            <label class="ppage__check">
              <input
                v-if="canWrite"
                type="checkbox"
                :checked="picked.has(l.id)"
                :disabled="!!l.converted || !known(l)"
                :aria-label="`轉單 ${itemLabel(l.code, l.name)}`"
                :data-testid="`mrp-pick-${l.id}`"
                @change="toggle(l, ($event.target as HTMLInputElement).checked)"
              />
              <span class="ppage__name">{{ itemLabel(l.code, l.name) }}</span>
              <span v-if="l.kind === 'subcontract'" class="badge" data-testid="mrp-subcontract">{{ l.kind_label ?? l.kind }}</span>
              <span v-else-if="!known(l)" class="badge" data-testid="mrp-kind">{{ l.kind_label ?? l.kind }}</span>
              <span v-if="l.late" class="badge mrp-late" data-testid="mrp-late">已落後</span>
            </label>
            <span class="ppage__meta num">{{ fmtQty(l.qty) }} {{ l.unit ?? "" }}</span>
            <span class="ppage__meta">建議下單日 {{ l.release_date ?? "—" }}　需要日 {{ l.due_date ?? "—" }}<template v-if="l.supplier_name">　{{ l.supplier_name }}</template></span>
            <span class="ppage__meta mrp-reason" data-testid="mrp-reason">{{ l.reason }}</span>
            <span v-if="l.drafts.length" class="ppage__meta" data-testid="mrp-drafts">{{ draftsText(l) }}</span>
            <span v-if="missingSupplier.has(l.item_id)" class="ppage__error" data-testid="mrp-supplier-missing">
              沒有預設供應商。<RouterLink :to="{ path: '/erp/items', query: l.code ? { q: l.code } : {} }" :data-testid="`mrp-item-link-${l.id}`">到商品設定預設供應商</RouterLink>
            </span>
            <span v-if="l.converted" class="ppage__meta" data-testid="mrp-converted">
              已轉單
              <RouterLink v-if="docPath(l.converted.kind, l.converted.id)" :to="docPath(l.converted.kind, l.converted.id)!">{{ l.converted.doc_no }}</RouterLink>
              <template v-else>{{ l.converted.doc_no }}</template>
            </span>
          </li>
        </ul>
      </section>

      <section class="ppage__section">
        <p v-if="error" class="ppage__error" role="alert" data-testid="mrp-error">{{ error }}</p>
        <div v-if="canWrite" class="ppage__actions">
          <button type="button" class="btn" :disabled="store.busy || !pickable.length" data-testid="mrp-pick-all" @click="pickAll">{{ pickable.length && pickable.every((l) => picked.has(l.id)) ? "全部取消" : "全選" }}</button>
          <button type="button" class="btn btn--primary" :disabled="store.busy || !pickedCount" data-testid="mrp-convert" @click="convert">一鍵轉單（{{ pickedCount }} 項）</button>
        </div>
        <p v-if="done" class="ppage__meta" role="status" data-testid="mrp-done">
          已建立草稿。<RouterLink v-if="docPath(done.kind, done.id)" :to="docPath(done.kind, done.id)!">打開第一張</RouterLink>
        </p>
      </section>
    </template>
    <p v-else-if="error" class="ppage__error" role="alert" data-testid="mrp-error">{{ error }}</p>
  </div>
</template>

<style scoped>
.mrp-row {
  flex-wrap: wrap;
}
.mrp-row--bad {
  border-left: 3px solid var(--danger);
  background: color-mix(in srgb, var(--danger) 8%, transparent);
}
.mrp-reason {
  flex-basis: 100%;
}
.mrp-late {
  color: var(--danger);
}
</style>
<style scoped src="../../company/prod.css"></style>
