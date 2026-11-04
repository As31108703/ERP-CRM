<script setup lang="ts">
import { reactive, ref } from "vue";
import type { ChannelAccountOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { useMasterList } from "../../shared/production/useMasterList";

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/sales/channel-accounts";
const list = useMasterList<ChannelAccountOut>(API);
const { items, loading, loadError, error: listError } = list;
const editing = ref<ChannelAccountOut | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive<Record<string, string>>({});
const FIELDS = ["name","platform","notes"];

function open(row: ChannelAccountOut | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  for (const k of FIELDS) v[k] = String(row ? ({ ...row, ...((row as unknown as { profile?: object }).profile ?? {}) } as Record<string, unknown>)[k] ?? "" : "");
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  const body = buildBody();
  if (typeof body === "string") {
    error.value = body;
    return;
  }
  const row = editing.value;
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
function buildBody(): Record<string, string | null> | string {
  const b: Record<string, string | null> = {};
  for (const k of FIELDS) b[k] = v[k].trim() || null;
  if (!b.name) return "請填寫帳號名稱。";
  return b;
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
          <span class="field__label">帳號名稱 *</span>
          <input v-model="v.name" type="text" maxlength="100" data-testid="channel-field-name" />
        </label>
        <label class="field">
          <span class="field__label">平台</span>
          <input v-model="v.platform" type="text" maxlength="100" data-testid="channel-field-platform" />
        </label>
        <label class="field">
          <span class="field__label">備註</span>
          <input v-model="v.notes" type="text" maxlength="500" data-testid="channel-field-notes" />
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
            <span class="ppage__name">{{ r.name }} <span v-if="r.archived_at" class="badge badge--muted">已封存</span></span>
            <span class="ppage__meta">{{ r.platform || "未填平台" }}{{ r.notes ? ` · ${r.notes}` : "" }}</span>
          </div>
          <div v-if="can('sales:write')" class="ppage__actions">
            <template v-if="r.archived_at">
              <button type="button" class="btn btn--sm" @click="list.setArchived(r, false)">還原</button>
            </template>
            <template v-else>
              <button type="button" class="btn btn--sm" :data-testid="`channel-edit-${r.id}`" @click="open(r)">修改</button>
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
