<script setup lang="ts">
import { computed, reactive, ref, shallowRef, watch } from "vue";
import type { ApiError } from "../../../api/client";
import type { AccAction, OpeningItemOut, OpeningItemRole } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { asApiError } from "./components/accountingApi";
import PartyPicker from "./components/PartyPicker.vue";
import PlainError from "./components/PlainError.vue";
import { fetchOpeningItems, parseAmount, VOUCHER_API, yuan } from "./components/voucherApi";

/**
 * 期初未沖項目（開帳日那天還沒收、還沒付的應收、應付、預收、預付、其他應付）：逐筆列出，可以新增、修改、移除。
 * 可以選的種類（`roles`）、按鈕與文字都照後端：新增照清單的 `create_actions`，每一筆照自己的 `actions`
 * （開帳傳票過帳後、或已經被收付款沖過時後端不給）。日期、金額的檢查由後端判斷並回白話訊息。
 * 新增、修改或移除後通知上層重新讀取（統制科目的金額跟著變）。
 */
const props = defineProps<{ roles: OpeningItemRole[]; reloadKey: number }>();
const emit = defineEmits<{ changed: [] }>();
const store = useWorkspaceStore();

const items = shallowRef<OpeningItemOut[]>([]);
const createActions = shallowRef<AccAction[]>([]);
const loadError = ref<ApiError | null>(null);
const error = ref<ApiError | null>(null);
const notice = ref("");

async function load(): Promise<void> {
  loadError.value = null;
  try {
    const res = await fetchOpeningItems();
    items.value = res.items ?? [];
    createActions.value = res.create_actions ?? [];
  } catch (err) {
    loadError.value = asApiError(err, "讀不到期初未沖項目，請稍後再試。");
  }
}
watch(() => props.reloadKey, () => void load(), { immediate: true });

const createAction = computed(() => createActions.value.find((a) => a.verb === "add_open_item") ?? null);
const actionOf = (i: OpeningItemOut, verb: string): AccAction | null => (i.actions ?? []).find((a) => a.verb === verb) ?? null;

/* ── 表單（新增與修改共用）─────────────── */
const blank = () => ({
  id: "",
  role: "",
  party_id: null as string | null,
  party_name: null as string | null,
  party_kind: "customer" as "customer" | "supplier",
  doc_no: "",
  doc_date: "",
  due_date: "",
  invoice_no: "",
  original_amount: "",
  open_amount: "",
});
const form = reactive(blank());
const editing = ref(false);
const removing = ref<string | null>(null);
const role = computed(() => props.roles.find((r) => r.role === form.role) ?? null);

function openForm(i: OpeningItemOut | null): void {
  error.value = null;
  notice.value = "";
  removing.value = null;
  Object.assign(form, blank());
  if (i) {
    Object.assign(form, {
      id: i.id,
      role: i.role ?? "",
      party_id: i.party_id,
      party_name: i.party_name,
      party_kind: i.party_kind === "supplier" ? "supplier" : "customer",
      doc_no: i.doc_no ?? "",
      doc_date: i.doc_date,
      due_date: i.due_date ?? "",
      invoice_no: i.invoice_no ?? "",
      original_amount: yuan(i.original_amount),
      open_amount: yuan(i.open_amount),
    });
  } else {
    form.role = props.roles[0]?.role ?? "";
  }
  editing.value = true;
}

function body(): Record<string, unknown> | string {
  const r = role.value;
  if (!r) return "請選擇是哪一種（應收、應付…）。";
  if (r.requires_party && !form.party_id) return "請選擇客戶或供應商。";
  if (!form.doc_date) return "請填單據日期。";
  const original = parseAmount(form.original_amount || form.open_amount);
  const open = parseAmount(form.open_amount);
  if (open === null || open <= 0) return "未沖金額要填大於 0 的整數元，例如 10,500。";
  if (original === null) return "原始金額要填整數元，例如 10,500。";
  return {
    side: r.side,
    role: r.role,
    party_id: form.party_id,
    doc_no: form.doc_no.trim() || "OPENING",
    doc_date: form.doc_date,
    due_date: form.due_date || null,
    invoice_no: form.invoice_no.trim() || null,
    original_amount: original,
    open_amount: open,
  };
}

async function submit(): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const b = body();
  if (typeof b === "string") {
    error.value = asApiError(null, b);
    return;
  }
  const res = form.id
    ? await store.run("PATCH", VOUCHER_API.openingItem(form.id), b, { localError: true })
    : await store.run("POST", VOUCHER_API.openingItems, b, { localError: true });
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有儲存成功，請再試一次。");
    return;
  }
  editing.value = false;
  notice.value = "期初未沖項目已儲存。";
  await load();
  emit("changed");
}

async function remove(i: OpeningItemOut): Promise<void> {
  if (store.busy) return;
  error.value = null;
  notice.value = "";
  const res = await store.run("DELETE", VOUCHER_API.openingItem(i.id), {}, { localError: true });
  removing.value = null;
  if (res === null) {
    error.value = asApiError(store.lastError, store.error || "沒有移除成功，請再試一次。");
    return;
  }
  notice.value = `${i.doc_no || "期初未沖項目"} 已移除。`;
  await load();
  emit("changed");
}
</script>

<template>
  <section class="ppage__section" data-testid="opening-items">
    <h2 class="ppage__section-title">期初未沖項目</h2>
    <p class="ppage__lead">開帳日那天別人還欠我們、或我們還欠別人的錢，逐筆記下來；之後收款、付款就可以直接沖這些項目。只知道總額時，單號填 OPENING。</p>
    <PlainError :error="loadError" testid="opening-items-load-error" />
    <p v-if="notice" class="acc-notice" role="status" data-testid="opening-items-notice">{{ notice }}</p>
    <p v-if="!loadError && !items.length" class="ppage__empty" data-testid="opening-items-empty">還沒有期初未沖項目。</p>
    <ul v-else class="ppage__list">
      <li v-for="i in items" :key="i.id" class="ppage__row" :data-testid="`opening-item-${i.id}`">
        <div class="ppage__main">
          <span class="ppage__name">{{ i.role_label || "" }}<template v-if="i.party_name"> · {{ i.party_name }}</template></span>
          <span class="ppage__meta">
            {{ i.doc_no }} · {{ i.doc_date }}<template v-if="i.due_date"> · {{ i.due_date }} 到期</template> · 還有 <span class="num">{{ yuan(i.open_amount) }}</span> 元<template v-if="i.original_amount !== i.open_amount">（原本 <span class="num">{{ yuan(i.original_amount) }}</span> 元）</template>
          </span>
        </div>
        <div class="ppage__actions">
          <button v-if="actionOf(i, 'update_open_item')" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`opening-item-edit-${i.id}`" @click="openForm(i)">
            {{ actionOf(i, "update_open_item")!.label }}
          </button>
          <template v-if="actionOf(i, 'delete_open_item')">
            <button v-if="removing !== i.id" type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`opening-item-remove-${i.id}`" @click="removing = i.id">
              {{ actionOf(i, "delete_open_item")!.label }}
            </button>
            <template v-else>
              <span class="ppage__meta">確定要{{ actionOf(i, "delete_open_item")!.label }}？</span>
              <button type="button" class="btn btn--sm btn--danger" :disabled="store.busy" :data-testid="`opening-item-remove-confirm-${i.id}`" @click="remove(i)">確定</button>
              <button type="button" class="btn btn--sm btn--ghost" @click="removing = null">先不要</button>
            </template>
          </template>
        </div>
      </li>
    </ul>

    <button v-if="createAction && !editing" type="button" class="btn btn--sm" data-testid="opening-item-add" @click="openForm(null)">{{ createAction.label }}</button>

    <form v-if="editing" class="ppage__form" novalidate data-testid="opening-item-form" @submit.prevent="submit">
      <label class="field">
        <span class="field__label">種類 *</span>
        <select v-model="form.role" data-testid="opening-item-role">
          <option v-for="r in roles" :key="r.role" :value="r.role">{{ r.label }}</option>
        </select>
      </label>
      <div class="field">
        <span class="field__label">客戶或供應商{{ role?.requires_party ? " *" : "（可以不選）" }}</span>
        <PartyPicker
          v-model="form.party_id"
          :kind="form.party_kind"
          :saved-label="form.party_name"
          testid="opening-item-party"
          @update:kind="form.party_kind = $event"
          @pick="form.party_name = $event?.name ?? null"
        />
      </div>
      <label class="field">
        <span class="field__label">單號</span>
        <input v-model="form.doc_no" type="text" maxlength="50" placeholder="OPENING" data-testid="opening-item-doc-no" />
      </label>
      <label class="field">
        <span class="field__label">單據日期 *</span>
        <input v-model="form.doc_date" type="date" data-testid="opening-item-doc-date" />
        <span class="field__hint">要在開帳日或之前。</span>
      </label>
      <label class="field">
        <span class="field__label">到期日</span>
        <input v-model="form.due_date" type="date" data-testid="opening-item-due-date" />
      </label>
      <label class="field">
        <span class="field__label">發票號碼</span>
        <input v-model="form.invoice_no" type="text" maxlength="50" data-testid="opening-item-invoice-no" />
      </label>
      <label class="field">
        <span class="field__label">原始金額（元）</span>
        <input v-model="form.original_amount" type="text" inputmode="numeric" class="num" data-testid="opening-item-original" />
        <span class="field__hint">空白時和還沒收（付）的金額相同。</span>
      </label>
      <label class="field">
        <span class="field__label">還沒收（付）的金額（元）*</span>
        <input v-model="form.open_amount" type="text" inputmode="numeric" class="num" data-testid="opening-item-open" />
      </label>
      <PlainError :error="error" testid="opening-item-error" />
      <div class="ppage__actions">
        <button type="submit" class="btn btn--primary btn--sm" :disabled="store.busy" data-testid="opening-item-save">儲存</button>
        <button type="button" class="btn btn--ghost btn--sm" @click="editing = false">取消</button>
      </div>
    </form>
    <PlainError v-if="!editing" :error="error" testid="opening-item-error" />
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.acc-notice {
  margin: 0;
  color: var(--ok);
}
</style>
