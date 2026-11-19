<script setup lang="ts">
import { computed, markRaw, reactive, ref } from "vue";
import { RouterLink } from "vue-router";
import { ApiError } from "../../../api/client";
import type { ChnUploadResult } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import { usePermissions } from "../../company/production";
import { erpErrorMessage } from "../../shared/production/errors";
import { CHN_API, connectPath, MAX_FILE_BYTES, PAYOUTS_PATH, readBase64 } from "./channelsApi";
import ImportPreview from "./ImportPreview.vue";

/**
 * 「上傳平台報表」拖放區：可以一次丟多個檔案，每個檔案各自送 `POST /api/v1/channels/imports`
 * （依序送，不必先選平台；後端辨識是哪個平台的哪種報表），每個檔案一張卡片：
 * - 超過 20 MB：直接說明，不送出；
 * - 409 `channel_account_required`：就地問後端的那句話（「這份蝦皮報表是哪個賣場的？」）並列出
 *   `detail.accounts`，選好後帶 `channel_account_id` 重送；沒有賣場時連到通路連線精靈；
 * - 409 `file_kind_ambiguous`：列出 `detail.candidates[].label`，選好後帶 `import_kind` 重送；
 * - 409 `file_is_settlement`：照登訊息並連到撥款對帳頁；
 * - 成功：卡片換成預檢（`ImportPreview`）。
 * 卡片只留 `File`；輪到這個檔案時才讀成 base64、送出後就丟掉（一次只有一個檔案的內容在記憶體裡），
 * 重送時重新讀同一個 `File`。
 */
const emit = defineEmits<{ imported: [] }>();
const store = useWorkspaceStore();
const { can, canOpen, hasModule } = usePermissions();
/** 撥款報表在撥款對帳頁上傳：要能打開那一頁、公司啟用撥款報表進件，而且能上傳（與撥款對帳頁的判斷相同）。 */
const payoutsOpen = computed(() => canOpen("erp-acc-payouts") && hasModule("settlement_inbox") && can("recon:write"));

type State = "reading" | "sending" | "account" | "kind" | "settlement" | "error" | "preview";
interface Entry {
  key: number;
  name: string;
  /** 原始檔案（重送時重新讀取）；撥款報表等不會再送的清掉。 */
  file: File | null;
  state: State;
  message: string;
  accounts: { id: string; display_name: string }[];
  candidates: { import_kind: string; label: string }[];
  accountId: string | null;
  importKind: string | null;
  batchId: string | null;
}

const entries = ref<Entry[]>([]);
const dragging = ref(false);
let seq = 0;
/** 一次送一個檔案（寫入一次只能一個）。 */
let queue: Promise<void> = Promise.resolve();

function detailList<T>(err: ApiError, key: string): T[] {
  const v = err.detail?.[key];
  return Array.isArray(v) ? (v as T[]) : [];
}

async function send(entry: Entry): Promise<void> {
  if (entry.file === null) return;
  entry.state = "sending";
  entry.message = "";
  let content: string;
  try {
    content = await readBase64(entry.file);
  } catch {
    entry.state = "error";
    entry.message = "讀不到這個檔案，請重新選擇。";
    entry.file = null;
    return;
  }
  const body: Record<string, unknown> = { file_name: entry.name, content_base64: content };
  if (entry.accountId) body.channel_account_id = entry.accountId;
  if (entry.importKind) body.import_kind = entry.importKind;
  const res = await store.run<ChnUploadResult>("POST", CHN_API.imports, body, { localError: true });
  if (res !== null && res.batch_id) {
    entry.state = "preview";
    entry.batchId = res.batch_id;
    entry.file = null;
    return;
  }
  const err = store.lastError;
  entry.message = err ? erpErrorMessage(err) : store.error || "沒有成功，請再試一次。";
  if (err instanceof ApiError && err.code === "channel_account_required") {
    entry.state = "account";
    entry.accounts = detailList(err, "accounts");
    entry.accountId = null;
  } else if (err instanceof ApiError && err.code === "file_kind_ambiguous") {
    entry.state = "kind";
    entry.candidates = detailList(err, "candidates");
    entry.importKind = null;
  } else if (err instanceof ApiError && err.code === "file_is_settlement") {
    entry.state = "settlement";
    entry.file = null;
  } else {
    entry.state = "error";
  }
}

function enqueue(entry: Entry): void {
  queue = queue.then(() => send(entry)).catch(() => undefined);
}

function add(file: File): void {
  const entry = reactive<Entry>({ key: ++seq, name: file.name, file: null, state: "reading", message: "", accounts: [], candidates: [], accountId: null, importKind: null, batchId: null }) as Entry;
  entries.value = [...entries.value, entry];
  if (file.size > MAX_FILE_BYTES) {
    entry.state = "error";
    entry.message = "檔案太大，單一檔案最多 20 MB。請在平台後台縮小匯出的日期範圍，分成幾個檔案上傳。";
    return;
  }
  entry.file = markRaw(file);
  enqueue(entry);
}

function addAll(files: FileList | File[] | null | undefined): void {
  for (const f of Array.from(files ?? [])) add(f);
}

function onChange(e: Event): void {
  const input = e.target as HTMLInputElement;
  addAll(input.files);
  input.value = "";
}
function onDrop(e: DragEvent): void {
  dragging.value = false;
  addAll(e.dataTransfer?.files);
}

function chooseAccount(entry: Entry, id: string): void {
  entry.accountId = id;
  enqueue(entry);
}
function chooseKind(entry: Entry, kind: string): void {
  entry.importKind = kind;
  enqueue(entry);
}
function retry(entry: Entry): void {
  enqueue(entry);
}
function remove(entry: Entry): void {
  entries.value = entries.value.filter((e) => e !== entry);
}
</script>

<template>
  <section class="ppage__section chn-upload" data-testid="upload-zone">
    <label
      class="chn-drop"
      :class="{ 'chn-drop--over': dragging }"
      data-testid="upload-drop"
      @dragover.prevent="dragging = true"
      @dragleave="dragging = false"
      @drop.prevent="onDrop"
    >
      <span class="chn-drop__title">上傳平台報表</span>
      <span class="chn-drop__lead">把平台後台下載的訂單報表拖到這裡，或按這裡選檔；可以一次放好幾個檔案。不用先選平台，系統會自己認。</span>
      <input type="file" multiple class="chn-drop__input" data-testid="upload-input" @change="onChange" />
    </label>

    <ul v-if="entries.length" class="chn-files">
      <li v-for="e in entries" :key="e.key" class="chn-file" :data-testid="`upload-file-${e.key}`">
        <div class="chn-file__head">
          <span class="chn-file__name">{{ e.name }}</span>
          <button v-if="e.state !== 'sending' && e.state !== 'reading'" type="button" class="btn btn--sm btn--ghost" :data-testid="`upload-remove-${e.key}`" @click="remove(e)">收起</button>
        </div>
        <p v-if="e.state === 'reading'" class="ppage__meta" role="status">等前一個檔案送完…</p>
        <p v-else-if="e.state === 'sending'" class="ppage__meta" role="status">辨識中…</p>

        <template v-else-if="e.state === 'account'">
          <p class="chn-file__ask" data-testid="upload-ask-account">{{ e.message }}</p>
          <div v-if="e.accounts.length" class="ppage__actions">
            <button v-for="a in e.accounts" :key="a.id" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`upload-account-${a.id}`" @click="chooseAccount(e, a.id)">{{ a.display_name }}</button>
          </div>
          <RouterLink v-else-if="canOpen('erp-channel-connect')" :to="connectPath()" class="btn btn--sm btn--primary" data-testid="upload-connect">新增通路</RouterLink>
        </template>

        <template v-else-if="e.state === 'kind'">
          <p class="chn-file__ask" data-testid="upload-ask-kind">{{ e.message }}</p>
          <div class="ppage__actions">
            <button v-for="c in e.candidates" :key="c.import_kind" type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`upload-kind-${c.import_kind}`" @click="chooseKind(e, c.import_kind)">{{ c.label }}</button>
          </div>
        </template>

        <template v-else-if="e.state === 'settlement'">
          <p class="erp-void" role="status" data-testid="upload-settlement">{{ e.message }}</p>
          <RouterLink v-if="payoutsOpen" :to="PAYOUTS_PATH" class="btn btn--sm" data-testid="upload-payouts-link">到撥款對帳頁</RouterLink>
        </template>

        <template v-else-if="e.state === 'error'">
          <p class="ppage__error" role="alert" data-testid="upload-error">{{ e.message }}</p>
          <button v-if="e.file !== null" type="button" class="btn btn--sm" :disabled="store.busy" @click="retry(e)">再試一次</button>
        </template>

        <ImportPreview v-else-if="e.state === 'preview' && e.batchId" :batch-id="e.batchId" @finished="emit('imported')" />
      </li>
    </ul>
  </section>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.chn-drop {
  display: grid;
  gap: 6px;
  justify-items: center;
  text-align: center;
  padding: 28px 16px;
  border: 2px dashed var(--line);
  border-radius: var(--radius-sm);
  cursor: pointer;
}
.chn-drop--over {
  border-color: var(--accent);
}
.chn-drop__title {
  font-size: 1.15rem;
  font-weight: 700;
}
.chn-drop__lead {
  color: var(--ink-dim);
  max-width: 560px;
}
.chn-drop__input {
  max-width: 100%;
}
.chn-files {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
}
.chn-file {
  display: grid;
  gap: 8px;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
  min-width: 0;
}
.chn-file__head {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
}
.chn-file__name {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.chn-file__ask {
  margin: 0;
  font-weight: 600;
}
</style>
