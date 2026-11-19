<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from "vue";
import { RouterLink, useRoute } from "vue-router";
import type { OpenErrorCode } from "../../../api/types";
import { erpErrorMessage } from "../../shared/production/errors";
import { errorAnchor, fetchEndpoints, fetchErrorCodes, OPENAPI_PATH, OPEN_API_BASE, type Endpoint } from "./errors";
import quickstartSh from "./examples/quickstart.sh?raw";
import verifyJs from "./examples/verify.js?raw";
import verifyPhp from "./examples/verify.php?raw";
import verifyPy from "./examples/verify.py?raw";

/**
 * 公開串接文件（`/developers`，兩種模式都不需要登入，R-23）。給官網工程師看：快速開始、驗證方式、
 * 每個端點（讀 OpenAPI 規格）、webhook 簽章驗證範例（直接顯示範例檔原文）、冪等鍵與重送與事件補查的建議、
 * 錯誤代碼（讀後端的錯誤代碼表，每個錯誤以 `error-<code>` 為錨點）。不從外部載入任何資源。
 * 後端錯誤回應的 `doc_url` 是 `/#/developers?error=<code>`：讀完錯誤代碼後捲到那一個。
 * 頁內目錄用按鈕捲動，不用 `#` 連結（網址的 `#` 已經是路由）。
 */
const route = useRoute();

const errors = ref<OpenErrorCode[]>([]);
const errorsLoaded = ref(false);
const errorsFailed = ref("");
const endpoints = ref<Endpoint[]>([]);
const endpointsLoaded = ref(false);
const endpointsFailed = ref("");

const SECTIONS = [
  { id: "docs-quickstart", label: "快速開始" },
  { id: "docs-auth", label: "金鑰與權限" },
  { id: "docs-endpoints", label: "端點" },
  { id: "docs-webhooks", label: "Webhook 與簽章" },
  { id: "docs-reliability", label: "冪等鍵、重送與補查" },
  { id: "docs-errors", label: "錯誤代碼" },
] as const;

const EXAMPLES = [
  { key: "php", label: "PHP", code: verifyPhp },
  { key: "node", label: "Node.js", code: verifyJs },
  { key: "python", label: "Python", code: verifyPy },
] as const;

const focused = ref("");

function scrollTo(id: string): void {
  document.getElementById(id)?.scrollIntoView?.({ block: "start", behavior: "smooth" });
}

/** 網址帶 `?error=<code>` 時捲到那個錯誤並標示。 */
async function focusError(): Promise<void> {
  const code = typeof route.query.error === "string" ? route.query.error : "";
  focused.value = code;
  if (!code || !errorsLoaded.value) return;
  await nextTick();
  document.getElementById(errorAnchor(code))?.scrollIntoView?.({ block: "start" });
}

async function loadErrors(): Promise<void> {
  try {
    errors.value = await fetchErrorCodes();
  } catch (err) {
    errorsFailed.value = erpErrorMessage(err);
  } finally {
    errorsLoaded.value = true;
  }
  await focusError();
}

async function loadEndpoints(): Promise<void> {
  try {
    endpoints.value = await fetchEndpoints();
  } catch (err) {
    endpointsFailed.value = erpErrorMessage(err);
  } finally {
    endpointsLoaded.value = true;
  }
}

watch(
  () => route.query.error,
  () => void focusError(),
);
/** 公開頁的分頁標題：不沿用登入後殼層設的「{公司名}｜正式環境」（T4 審查 M8）。 */
const DOCS_TITLE = "開放 API 串接文件";
onMounted(() => {
  document.title = DOCS_TITLE;
  void loadErrors();
  void loadEndpoints();
});
</script>

<template>
  <div class="docs" data-testid="page-developers-docs">
    <header class="docs__head">
      <p class="docs__kicker">給官網工程師</p>
      <h1 class="docs__title">開放 API 串接文件</h1>
      <p class="docs__lead">
        讓官網把訂單送進來、查詢出貨與發票，並在狀態改變時收到簽章過的 webhook。先在模擬環境的沙盒測完，再換成正式金鑰；兩邊的端點、驗證規則、錯誤格式與 webhook 格式完全相同。
      </p>
      <nav class="docs__toc" aria-label="文件目錄">
        <button v-for="s in SECTIONS" :key="s.id" type="button" class="btn btn--sm" @click="scrollTo(s.id)">{{ s.label }}</button>
        <a class="btn btn--sm" :href="OPENAPI_PATH" download="openapi.json" data-testid="docs-openapi">下載 openapi.json</a>
        <RouterLink to="/" class="btn btn--sm">回到系統</RouterLink>
      </nav>
    </header>

    <section :id="SECTIONS[0].id" class="docs__section">
      <h2>快速開始</h2>
      <ol class="docs__steps">
        <li>
          <strong>沙盒：</strong>打開模擬環境、建立工作區，到「開發者」頁建立一把 <code>erp_test_</code> 開頭的金鑰。沙盒的資料不會進正式帳本；沙盒工作區閒置會被清除，金鑰也會一起失效。
        </li>
        <li><strong>第一張訂單：</strong>用 <code>GET /products</code> 查商品編號，再以 <code>POST /orders</code> 建立訂單（下面範例的第 1、2 步）。</li>
        <li>
          <strong>收 webhook：</strong>在「開發者」頁新增 webhook 端點、保存只顯示一次的密鑰，按「傳送測試事件」確認收得到；沙盒可以用
          <code>POST /sandbox/orders/{external_order_id}/simulate</code> 模擬出貨、送達、退回與開立發票，不必等真的出貨。
        </li>
        <li>
          <strong>換正式金鑰：</strong>老闆在正式環境的「開發者」頁建立 <code>erp_live_</code> 開頭的金鑰與 webhook 端點，官網只要換掉網址、金鑰與密鑰，程式不用改。
        </li>
      </ol>
      <pre class="docs__code" data-testid="docs-example-curl"><code>{{ quickstartSh }}</code></pre>
    </section>

    <section :id="SECTIONS[1].id" class="docs__section">
      <h2>金鑰與權限</h2>
      <ul class="docs__list">
        <li>每個請求帶 <code>Authorization: Bearer &lt;金鑰&gt;</code>。不需要登入、不使用 cookie。</li>
        <li>金鑰只在建立當下顯示一次，系統只保存雜湊；遺失時請在「開發者」頁撤銷後重新建立。撤銷立即生效。</li>
        <li>建立金鑰時勾選它能做的事（權限範圍）；不足時回 <code>403 scope_missing</code>，並說明缺哪一個。每個端點需要的權限範圍列在下面。</li>
        <li>可以限定呼叫的 IP；每把金鑰有每分鐘的請求上限，超過時回 <code>429</code> 並附 <code>Retry-After</code>。</li>
      </ul>
    </section>

    <section :id="SECTIONS[2].id" class="docs__section" data-testid="docs-endpoints">
      <h2>端點</h2>
      <p>前綴 <code>{{ OPEN_API_BASE }}</code>。欄位的完整說明在 <a :href="OPENAPI_PATH" download="openapi.json">openapi.json</a>（OpenAPI 3.1，可匯入 Postman 等工具）。</p>
      <p v-if="endpointsFailed" class="docs__note" role="alert">端點清單暫時讀不到：{{ endpointsFailed }}</p>
      <p v-else-if="!endpointsLoaded" class="docs__note" role="status">讀取中…</p>
      <dl v-else class="docs__endpoints">
        <template v-for="e in endpoints" :key="`${e.method} ${e.path}`">
          <dt><code class="docs__method">{{ e.method }} {{ e.path }}</code></dt>
          <dd>
            <span v-if="e.summary">{{ e.summary }}</span>
            <span v-if="e.scopes.length" class="docs__scopes">權限範圍：<code v-for="s in e.scopes" :key="s">{{ s }}</code></span>
            <span v-if="e.description" class="docs__desc">{{ e.description }}</span>
          </dd>
        </template>
      </dl>
    </section>

    <section :id="SECTIONS[3].id" class="docs__section">
      <h2>Webhook 與簽章</h2>
      <p>事件發生時（訂單成立、取消、出貨、送達、退回、開立與作廢發票、折讓），系統以 <code>POST</code> 把 JSON 送到你設定的網址：</p>
      <pre class="docs__code"><code>Content-Type: application/json
Erp-Event-Id: evt_…            （全域唯一，用來去重）
Erp-Event-Type: order.shipped
Erp-Signature: t=1793679776,v1=&lt;hex&gt;[,v1=&lt;hex&gt;]</code></pre>
      <ul class="docs__list">
        <li><code>v1</code> = HMAC-SHA256(密鑰, <code>"{t}.{原始本文}"</code>) 的十六進位小寫。一定要用收到的原始本文計算，不要先解析 JSON 再重新產生。</li>
        <li>輪換密鑰後 24 小時內會同時附上新舊兩個 <code>v1</code>，任一個相符就算通過。</li>
        <li>拒絕 <code>t</code> 與現在相差超過 5 分鐘的請求；比對時用常數時間比較。</li>
        <li>內容只有訂單編號、狀態、物流或發票資訊與 <code>order.version</code>，不含收件人個資；需要完整資料時用 <code>GET /orders/{external_order_id}</code>。</li>
        <li>10 秒內回 2xx 才算收到；不會跟隨重導。</li>
      </ul>
      <p>驗證範例（三個語言的函式行為相同；命令列的 openssl 版本在上面快速開始範例的第 6 步）：</p>
      <div v-for="ex in EXAMPLES" :key="ex.key" class="docs__example">
        <h3>{{ ex.label }}</h3>
        <pre class="docs__code" :data-testid="`docs-example-${ex.key}`"><code>{{ ex.code }}</code></pre>
      </div>
    </section>

    <section :id="SECTIONS[4].id" class="docs__section">
      <h2>冪等鍵、重送與補查</h2>
      <ul class="docs__list">
        <li>
          <strong>冪等鍵：</strong>每個寫入請求都要帶 <code>Idempotency-Key</code>（英數字與 <code>_ . : -</code>，最多 100 字元）。逾時或斷線時用<strong>同一把</strong>重送，會拿到第一次的結果，不會重複建立；收據保留 24 小時。
        </li>
        <li>
          <strong>訂單編號是權威鍵：</strong>同一個 <code>external_order_id</code>、同樣內容重送會拿到既有訂單；內容不同會回 <code>409 order_conflict</code>。訂單成立後不能用重送改內容，要改請先取消，再用新的訂單編號送出。
        </li>
        <li>
          <strong>webhook 重送：</strong>沒收到 2xx 時會在 1 分、5 分、30 分、2 小時、6 小時、12 小時後重送，之後每天一次，滿 3 天仍失敗就停止；連續 3 天都送不到的端點會被停用並通知老闆。投遞不保證順序，請以 <code>Erp-Event-Id</code> 去重、以 <code>order.version</code> 丟棄較舊的事件。
        </li>
        <li>
          <strong>事件補查：</strong>官網停機或漏收時，用 <code>GET /events?since=…</code> 補查最近 30 天的事件，內容與 webhook 相同；也可以用 <code>GET /orders?updated_since=…</code> 對帳。
        </li>
      </ul>
    </section>

    <section :id="SECTIONS[5].id" class="docs__section" data-testid="docs-errors">
      <h2>錯誤代碼</h2>
      <p>錯誤回應的 <code>error</code> 物件有 <code>code</code>、白話的 <code>message</code>，以及指向這裡的 <code>doc_url</code>。</p>
      <p v-if="errorsFailed" class="docs__note" role="alert" data-testid="docs-errors-failed">錯誤代碼表暫時讀不到：{{ errorsFailed }}</p>
      <p v-else-if="!errorsLoaded" class="docs__note" role="status">讀取中…</p>
      <div
        v-for="e in errors"
        :id="errorAnchor(e.code)"
        :key="e.code"
        class="docs__error"
        :class="{ 'docs__error--focused': focused === e.code }"
      >
        <h3><code>{{ e.code }}</code> <span class="docs__status num">{{ e.status }}</span></h3>
        <p>{{ e.title }}</p>
        <p class="docs__fix">怎麼修正：{{ e.fix }}</p>
      </div>
    </section>
  </div>
</template>

<style scoped>
.docs {
  display: grid;
  gap: 20px;
  max-width: 920px;
  margin: 0 auto;
  padding: 24px 16px 48px;
  color: var(--ink);
  overflow-wrap: anywhere;
}
.docs__head {
  display: grid;
  gap: 10px;
}
.docs__kicker {
  margin: 0;
  font-size: 0.8rem;
  letter-spacing: 0.08em;
  color: var(--ink-dim);
}
.docs__title {
  margin: 0;
  font-size: 1.6rem;
}
.docs__lead {
  margin: 0;
  color: var(--ink-dim);
}
.docs__toc {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.docs__section {
  display: grid;
  gap: 10px;
  padding: 16px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm);
}
.docs__section h2 {
  margin: 0;
  font-size: 1.2rem;
}
.docs__section h3 {
  margin: 0;
  font-size: 1rem;
}
.docs__section p {
  margin: 0;
}
.docs__steps,
.docs__list {
  margin: 0;
  padding-left: 1.4em;
  display: grid;
  gap: 8px;
}
.docs__code {
  margin: 0;
  padding: 10px 12px;
  max-width: 100%;
  overflow-x: auto;
  font-family: var(--font-mono);
  font-size: 0.82rem;
  line-height: 1.5;
  border: 1px solid var(--line);
  background: var(--bg-deep, var(--bg));
  white-space: pre;
  overflow-wrap: normal;
}
.docs__example {
  display: grid;
  gap: 6px;
}
.docs__endpoints {
  margin: 0;
  display: grid;
  gap: 4px 12px;
}
.docs__endpoints dt {
  margin-top: 8px;
}
.docs__endpoints dd {
  margin: 0 0 0 1em;
  display: grid;
  gap: 2px;
}
.docs__method {
  font-weight: 600;
}
.docs__scopes code {
  margin-right: 6px;
}
.docs__desc {
  color: var(--ink-dim);
  font-size: 0.9rem;
}
.docs__note {
  color: var(--ink-dim);
}
.docs__error {
  display: grid;
  gap: 4px;
  padding: 10px 12px;
  border-left: 3px solid var(--line-strong, var(--line));
}
.docs__error--focused {
  border-left-color: var(--accent);
  background: color-mix(in srgb, var(--accent) 10%, transparent);
}
.docs__status {
  margin-left: 6px;
  color: var(--ink-dim);
  font-weight: 400;
}
.docs__fix {
  color: var(--ink-dim);
}
@media (max-width: 760px) {
  .docs {
    padding: 16px 16px 32px;
  }
  .docs__title {
    font-size: 1.3rem;
  }
}
</style>
