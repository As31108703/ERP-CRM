<script setup lang="ts">
import { nextTick, onMounted, ref, shallowRef } from "vue";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import Dialog from "../../ui/Dialog.vue";
import MarkdownText from "../../ui/MarkdownText.vue";
import { errorText, get, LAUNCH_API, taipeiInputToIso, write, type LegalDocFull, type LegalDocRow, type Option } from "../platformApi";

/**
 * 條款發布（`legal.manage`：管理員）：服務條款、隱私權政策、個資委託處理條款的所有版本
 * （是否為目前版本、同意人數），與發布新版本的表單（Markdown 預覽、重大變更勾選與差異摘要）。
 * 已發布的版本只能查看，不能修改（後端與資料庫都拒絕），要改就發布新版本；重大變更會請使用者重新同意。
 * 發布是敏感操作：後端要求時開重新驗證對話框。文件名稱與錯誤訊息照登後端。
 */
const docs = shallowRef<LegalDocRow[]>([]);
const kinds = shallowRef<Option[]>([]);
const loading = ref(false);
const loadError = ref("");
const done = ref("");
const doneEl = ref<HTMLElement | null>(null);

async function load(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    const res = await get<{ documents: LegalDocRow[]; kinds: Option[] }>(LAUNCH_API.legal);
    docs.value = res.documents;
    kinds.value = res.kinds;
    if (!form.value.kind && res.kinds.length) form.value.kind = res.kinds[0].value;
  } catch (err) {
    loadError.value = errorText(err);
  } finally {
    loading.value = false;
  }
}
onMounted(load);

// ── 查看已發布的版本（唯讀） ──
const viewing = shallowRef<LegalDocFull | null>(null);
const viewError = ref("");
const viewEl = ref<HTMLElement | null>(null);

async function view(kind: string, version: number): Promise<void> {
  viewError.value = "";
  try {
    viewing.value = await get<LegalDocFull>(LAUNCH_API.legalVersion(kind, version));
    await nextTick();
    viewEl.value?.focus();
  } catch (err) {
    viewError.value = errorText(err);
  }
}

// ── 發布新版本 ──
const form = ref({ kind: "", content: "", effective: "", material: false, summary: "" });
const preview = ref(false);
const busy = ref(false);
const error = ref("");
/** 發布前的確認：發布後不能修改，先重述種類、是否重大變更與生效時間。 */
const confirming = shallowRef<{ body: Record<string, unknown>; label: string; material: boolean; effective: string } | null>(null);

function publish(): void {
  if (busy.value) return;
  error.value = "";
  done.value = "";
  const f = form.value;
  if (!f.content.trim()) {
    error.value = "請填文件內容。";
    return;
  }
  const body: Record<string, unknown> = { kind: f.kind, content_md: f.content, material_change: f.material };
  if (f.effective) {
    const at = taipeiInputToIso(f.effective);
    if (!at) {
      error.value = "請填正確的生效時間。";
      return;
    }
    body.effective_at = at;
  }
  if (f.summary.trim()) body.summary = f.summary.trim();
  const label = kinds.value.find((k) => k.value === f.kind)?.label ?? f.kind;
  confirming.value = { body, label, material: f.material, effective: typeof body.effective_at === "string" ? formatDateTime(body.effective_at) : "" };
}

async function confirmPublish(): Promise<void> {
  const pending = confirming.value;
  if (!pending || busy.value) return;
  // 先關掉確認框，後端要求重新驗證時只會有重新驗證的對話框
  confirming.value = null;
  const body = pending.body;
  const f = form.value;
  busy.value = true;
  try {
    const res = await write<{ kind: string; version: number }>("POST", LAUNCH_API.legal, body);
    const label = kinds.value.find((k) => k.value === res.result.kind)?.label ?? res.result.kind;
    form.value = { kind: f.kind, content: "", effective: "", material: false, summary: "" };
    preview.value = false;
    done.value = `已發布${label}第 ${res.result.version} 版。發布後不能修改，要改請發布新版本。`;
    await load();
    await view(res.result.kind, res.result.version);
    await nextTick();
    doneEl.value?.focus();
  } catch (err) {
    error.value = errorText(err);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-legal">
    <PageHead code="PLATFORM · LEGAL" title="條款發布" lead="發布服務條款、隱私權政策與個資委託處理條款。已發布的版本不能修改，只能發布新版本。" />
    <p v-if="loadError" class="pf-error" role="alert" data-testid="legal-error">{{ loadError }}</p>
    <div ref="doneEl" tabindex="-1" class="pf-result">
      <p v-if="done" class="pf-ok" role="status" data-testid="legal-done">{{ done }}</p>
    </div>

    <section class="pf-section" aria-labelledby="legal-versions">
      <h2 id="legal-versions" class="pf-section__title">已發布的版本</h2>
      <p v-if="!loading && !loadError && docs.length === 0" class="pf-empty" data-testid="legal-empty">還沒有發布任何文件。</p>
      <table v-else-if="docs.length" class="pf-table" data-testid="legal-table">
        <caption class="sr-only">條款版本</caption>
        <thead>
          <tr>
            <th scope="col">文件</th>
            <th scope="col">版本</th>
            <th scope="col">生效時間</th>
            <th scope="col">重大變更</th>
            <th scope="col">同意人數</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="d in docs" :key="`${d.kind}:${d.version}`" :data-testid="`legal-row-${d.kind}-${d.version}`">
            <td data-label="文件">
              {{ d.label }}
              <span v-if="d.current" class="badge badge--ok">目前版本</span>
            </td>
            <td data-label="版本">第 {{ d.version }} 版</td>
            <td data-label="生效時間">{{ formatDateTime(d.effective_at) }}</td>
            <td data-label="重大變更">{{ d.material_change ? "是" : "否" }}</td>
            <td data-label="同意人數">{{ d.acceptances }}</td>
            <td data-label="操作">
              <button type="button" class="btn btn--sm btn--ghost" :data-testid="`legal-view-${d.kind}-${d.version}`" @click="view(d.kind, d.version)">查看</button>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-if="viewError" class="pf-error" role="alert" data-testid="legal-view-error">{{ viewError }}</p>
    </section>

    <section v-if="viewing" ref="viewEl" tabindex="-1" class="pf-section pf-legal-view" aria-labelledby="legal-view-title" data-testid="legal-view">
      <div class="pf-section__head">
        <h2 id="legal-view-title" class="pf-section__title">{{ viewing.label }}第 {{ viewing.version }} 版</h2>
        <span class="badge badge--muted" data-testid="legal-view-readonly">已發布・唯讀</span>
      </div>
      <p class="pf-lead">
        {{ formatDateTime(viewing.effective_at) }} 起生效・{{ formatDateTime(viewing.published_at) }} 發布・{{ viewing.material_change ? "重大變更" : "一般修訂" }}
      </p>
      <p v-if="viewing.summary" class="pf-lead pf-pre" data-testid="legal-view-summary">差異摘要：{{ viewing.summary }}</p>
      <MarkdownText :source="viewing.content_md" data-testid="legal-view-content" />
      <div class="pf-actions">
        <button type="button" class="btn btn--sm btn--ghost" data-testid="legal-view-close" @click="viewing = null">關閉</button>
      </div>
    </section>

    <section class="pf-section" aria-labelledby="legal-publish">
      <h2 id="legal-publish" class="pf-section__title">發布新版本</h2>
      <form class="pf-form" novalidate data-testid="legal-form" @submit.prevent="publish">
        <label class="field">
          <span class="field__label">文件</span>
          <select v-model="form.kind" data-testid="legal-kind">
            <option v-for="k in kinds" :key="k.value" :value="k.value">{{ k.label }}</option>
          </select>
        </label>
        <label class="field">
          <span class="field__label">內容（Markdown）</span>
          <textarea v-model="form.content" rows="14" maxlength="200000" data-testid="legal-content" />
          <span class="field__hint">可以用 # 標題、- 項目清單、1. 編號清單與 **粗體**；其他標記照原樣顯示成文字。</span>
        </label>
        <div class="pf-actions">
          <button type="button" class="btn btn--sm" :aria-pressed="preview" data-testid="legal-preview-toggle" @click="preview = !preview">
            {{ preview ? "收起預覽" : "預覽" }}
          </button>
        </div>
        <div v-if="preview" class="pf-legal-preview" data-testid="legal-preview">
          <MarkdownText :source="form.content" />
        </div>
        <label class="field">
          <span class="field__label">生效時間（臺北時間；選填，不填就是發布當下）</span>
          <input v-model="form.effective" type="datetime-local" data-testid="legal-effective" />
        </label>
        <label class="pf-check">
          <input v-model="form.material" type="checkbox" data-testid="legal-material" />
          重大變更（生效後請已同意的人重新同意）
        </label>
        <label class="field">
          <span class="field__label">差異摘要{{ form.material ? "" : "（選填）" }}</span>
          <textarea v-model="form.summary" rows="3" maxlength="2000" data-testid="legal-summary" />
          <span class="field__hint">使用者重新同意前會先看到這段，請用白話說明改了什麼。</span>
        </label>
        <p v-if="error" class="pf-error" role="alert" data-testid="legal-form-error">{{ error }}</p>
        <div class="pf-actions">
          <button type="submit" class="btn btn--primary" :disabled="busy || !form.kind" data-testid="legal-publish">{{ busy ? "發布中…" : "發布" }}</button>
        </div>
      </form>
    </section>

    <Dialog :open="confirming !== null" title="確認發布" @close="confirming = null">
      <div v-if="confirming" class="pf-form" data-testid="legal-confirm">
        <p class="pf-lead">
          要發布新版的「{{ confirming.label }}」，{{ confirming.effective ? `${confirming.effective}（臺北時間）起生效` : "發布後立即生效" }}。
        </p>
        <p v-if="confirming.material" class="pf-warn" data-testid="legal-confirm-material">這是重大變更：生效後，已同意的人要看過差異摘要再重新同意。</p>
        <p v-else class="pf-lead">這是一般修訂：已同意的人不需要重新同意。</p>
        <p class="pf-lead">發布後不能修改或刪除，要改只能再發布新版本。</p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--ghost" data-testid="legal-confirm-cancel" @click="confirming = null">取消</button>
        <button type="button" class="btn btn--primary" :disabled="busy" data-testid="legal-confirm-submit" @click="confirmPublish">確認發布</button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.pf-result {
  display: grid;
  gap: 8px;
  outline: none;
}
.pf-result:empty {
  display: none;
}
.pf-legal-view {
  outline: none;
}
.pf-legal-preview {
  padding: 12px 14px;
  border: 1px dashed var(--line-strong);
}
</style>
