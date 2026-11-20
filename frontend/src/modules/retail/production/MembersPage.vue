<script setup lang="ts">
import { onMounted, reactive, ref } from "vue";
import { RouterLink, useRoute } from "vue-router";
import { ApiError, get } from "../../../api/client";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import PageHead from "../../shared/PageHead.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import { docPath } from "../../shared/production/routes";
import { fmtQty } from "../../shared/production/qty";
import { useMasterList } from "../../shared/production/useMasterList";
import MaskedValue from "../../../ui/MaskedValue.vue";
import ListExportButton from "../../shared/production/ListExportButton.vue";
import { isMasked } from "../../privacy/production/privacyApi";

/** 零售會員：手機號碼只留數字比對，同一支手機只能登記一位會員。 */
interface Member { id: string; member_no: string; name: string; phone: string | null; email: string | null; birthday: string | null; joined_on: string | null; notes: string | null; archived_at: string | null; row_version: number; pii_masked?: string[] }
interface Hit { kind: string; kind_label?: string; doc_id: string; doc_no: string; doc_date?: string; item_name?: string | null; qty?: string | null; amount?: string | number | null }

const store = useWorkspaceStore();
const { can } = usePermissions();
const API = "/api/v1/retail/members";
const list = useMasterList<Member>(API);
const { items, loading, loadError, error: listError, q, showArchived } = list;
const editing = ref<Member | null>(null);
const creating = ref(false);
const error = ref("");
const v = reactive({ member_no: "", name: "", phone: "", email: "", birthday: "", notes: "" });
const historyOf = ref<string | null>(null);
const history = ref<Hit[]>([]);
const historyError = ref("");

function open(row: Member | null): void {
  editing.value = row;
  creating.value = row === null;
  error.value = "";
  v.member_no = row?.member_no ?? "";
  v.name = row?.name ?? "";
  v.phone = row?.phone ?? "";
  v.email = row?.email ?? "";
  v.birthday = row?.birthday ?? "";
  v.notes = row?.notes ?? "";
}
function close(): void {
  editing.value = null;
  creating.value = false;
}

/** 從個資請求的「更正（連到原紀錄）」進來（`?record={id}`）：讀那一位會員並打開修改表單。 */
const route = useRoute();
const linkError = ref("");
onMounted(async () => {
  const id = route.query.record;
  if (typeof id !== "string" || !id || !can("retail:write")) return;
  try {
    open(await get<Member>(`${API}/${encodeURIComponent(id)}`));
  } catch (err) {
    linkError.value = erpErrorMessage(err);
  }
});

function explain(): string {
  const err = store.lastError;
  if (err instanceof ApiError && err.code === "phone_taken") return "這支手機號碼已經登記給另一位會員了（0912-345-678 和 0912345678 視為同一支）。請確認是不是同一個人，或到會員清單搜尋他。";
  if (err instanceof ApiError && err.code === "code_taken") return "這個會員編號已經有人使用，請換一個，或留白讓系統自動編號。";
  return err ? erpErrorMessage(err) : store.error;
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = "";
  if (!v.name.trim()) {
    error.value = "請填寫會員姓名。";
    return;
  }
  const body: Record<string, unknown> = { name: v.name.trim(), phone: v.phone.trim() || null, email: v.email.trim() || null, birthday: v.birthday || null, notes: v.notes.trim() || null };
  if (v.member_no.trim()) body.member_no = v.member_no.trim();
  const row = editing.value;
  const res = row ? await store.run("PATCH", `${API}/${encodeURIComponent(row.id)}`, body, { localError: true, recordVersion: row.row_version }) : await store.run("POST", API, body, { localError: true });
  if (res === null) {
    error.value = explain();
    return;
  }
  close();
  await list.load();
}

async function toggleHistory(m: Member): Promise<void> {
  if (historyOf.value === m.id) {
    historyOf.value = null;
    return;
  }
  historyOf.value = m.id;
  history.value = [];
  historyError.value = "";
  try {
    const res = await get<{ items: Hit[] }>(`${API}/${encodeURIComponent(m.id)}/history`);
    history.value = res.items;
  } catch (err) {
    historyError.value = erpErrorMessage(err);
  }
}
</script>

<template>
  <div class="ppage" data-testid="page-members">
    <PageHead code="MBR" title="會員" lead="記下常客的姓名與手機，門市銷售與通路訂單帶到同一支手機，就能查到他買過什麼。">
      <button v-if="can('retail:write')" type="button" class="btn btn--primary" data-testid="member-create" @click="open(null)">新增會員</button>
    </PageHead>
    <form class="ppage__inline" role="search" @submit.prevent="list.search()">
      <input v-model="q" type="search" maxlength="100" placeholder="搜尋姓名、手機或會員編號" aria-label="搜尋會員" />
      <button type="submit" class="btn">搜尋</button>
      <label class="ppage__check"><input v-model="showArchived" type="checkbox" /> 顯示已封存</label>
    </form>
    <ListExportButton url="/api/v1/retail/members/export" filename="會員.csv" />
    <section v-if="creating || editing" class="ppage__section">
      <h2 class="ppage__section-title">{{ editing ? "修改會員" : "新增會員" }}</h2>
      <form class="ppage__form" novalidate data-testid="member-form" @submit.prevent="submit">
        <label class="field"><span class="field__label">姓名 *</span><input v-model="v.name" type="text" maxlength="200" data-testid="member-field-name" /></label>
        <label class="field"><span class="field__label">手機</span><input v-model="v.phone" type="text" maxlength="50" inputmode="tel" data-testid="member-field-phone" /></label>
        <label class="field"><span class="field__label">Email</span><input v-model="v.email" type="text" maxlength="200" data-testid="member-field-email" /></label>
        <label class="field"><span class="field__label">生日</span><input v-model="v.birthday" type="date" data-testid="member-field-birthday" /></label>
        <label class="field"><span class="field__label">會員編號</span><input v-model="v.member_no" type="text" maxlength="40" placeholder="不填就由系統編號" data-testid="member-field-member_no" /></label>
        <label class="field"><span class="field__label">備註</span><textarea v-model="v.notes" rows="2" maxlength="2000" data-testid="member-field-notes" /></label>
        <p v-if="error" class="ppage__error" role="alert" data-testid="member-error">{{ error }}</p>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="member-save">儲存</button>
          <button type="button" class="btn btn--ghost" :disabled="store.busy" @click="close">取消</button>
        </div>
      </form>
    </section>
    <section class="ppage__section">
      <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
      <p v-if="listError" class="ppage__error" role="alert">{{ listError }}</p>
      <p v-if="linkError" class="ppage__error" role="alert" data-testid="member-link-error">{{ linkError }}</p>
      <p v-if="!loading && !loadError && items.length === 0" class="ppage__empty">還沒有會員。</p>
      <ul class="ppage__list">
        <li v-for="r in items" :key="r.id" class="ppage__row" data-testid="member-row">
          <div class="ppage__main">
            <span class="ppage__name">{{ r.name }} <span v-if="r.archived_at" class="badge badge--muted">已封存</span></span>
            <span class="ppage__meta">{{ r.member_no }}<template v-if="r.phone"> · <MaskedValue :value="r.phone" target-kind="member" :target-id="r.id" field="phone" :masked="isMasked(r, 'phone')" label="手機" /></template>{{ r.email ? ` · ${r.email}` : "" }}</span>
            <ul v-if="historyOf === r.id" class="ppage__list" data-testid="member-history">
              <li v-if="historyError" class="ppage__error" role="alert">{{ historyError }}</li>
              <li v-else-if="!history.length" class="ppage__empty">還沒有購買紀錄。</li>
              <li v-for="h in history" :key="`${h.kind}-${h.doc_id}-${h.item_name}`" class="ppage__meta">
                {{ h.doc_date }} {{ h.kind_label ?? "" }}
                <RouterLink v-if="docPath(h.kind, h.doc_id)" :to="docPath(h.kind, h.doc_id)!">{{ h.doc_no }}</RouterLink><template v-else>{{ h.doc_no }}</template>
                <template v-if="h.item_name"> · {{ h.item_name }}</template><template v-if="h.qty"> × {{ fmtQty(h.qty) }}</template>
              </li>
            </ul>
          </div>
          <div class="ppage__actions">
            <button type="button" class="btn btn--sm" :data-testid="`member-history-${r.id}`" @click="toggleHistory(r)">購買紀錄</button>
            <template v-if="can('retail:write')">
              <button v-if="r.archived_at" type="button" class="btn btn--sm" @click="list.setArchived(r, false)">還原</button>
              <template v-else>
                <button type="button" class="btn btn--sm" @click="open(r)">修改</button>
                <button type="button" class="btn btn--sm btn--ghost" @click="list.setArchived(r, true)">封存</button>
              </template>
            </template>
          </div>
        </li>
      </ul>
      <button v-if="list.cursor.value" type="button" class="btn" :disabled="loading" @click="list.load(true)">載入更多</button>
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
