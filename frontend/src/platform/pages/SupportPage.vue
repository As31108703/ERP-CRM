<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import { enterSupport, errorText, get, PLATFORM_API, supportEntryUrl, type PlatformSupportGrant } from "../platformApi";

/**
 * 支援（`support.view`：營運客服、管理員）：公司老闆在「支援授權」頁允許的、目前有效的授權
 * （不指定人員，或指定給自己）。按「進入」後以新分頁開啟後端給的一次性入口（60 秒內有效），
 * 在那個分頁裡唯讀查看該公司；每一次查看都會記在該公司的稽核紀錄。
 * 入口開在一般使用者前端的網域（後端的 `app_url`），不開在平台後台的網域：支援檢視顯示的是公司的
 * 資料，不能與持有平台工作階段的平台後台同一個 origin。沒有 `app_url` 時才退回相對的 `url`。
 *
 * 新分頁在按下按鈕的當下先開（瀏覽器才不會當成彈出視窗擋掉），切斷與這個分頁的關聯（`opener`），
 * 拿到入口後再前往；失敗時關掉那個分頁並照登後端的訊息。
 */
const grants = shallowRef<PlatformSupportGrant[]>([]);
const loaded = ref(false);
const error = ref("");
const entering = ref<number | null>(null);

async function load(): Promise<void> {
  error.value = "";
  try {
    grants.value = await get<PlatformSupportGrant[]>(PLATFORM_API.supportGrants);
  } catch (err) {
    error.value = errorText(err);
  } finally {
    loaded.value = true;
  }
}
onMounted(load);

async function enter(grant: PlatformSupportGrant): Promise<void> {
  if (entering.value !== null) return;
  error.value = "";
  const tab = window.open("", "_blank");
  if (!tab) {
    error.value = "瀏覽器擋住了新分頁。請允許這個網站開啟新分頁後，再按一次「進入」。";
    return;
  }
  tab.opener = null;
  entering.value = grant.id;
  try {
    const res = await enterSupport(grant.id);
    tab.location.href = supportEntryUrl(res);
  } catch (err) {
    tab.close();
    // 授權可能剛到期或被撤銷：重新讀取清單，再顯示後端的訊息
    const message = errorText(err);
    await load();
    error.value = message;
  } finally {
    entering.value = null;
  }
}
</script>

<template>
  <div class="pf-page" data-testid="platform-support">
    <PageHead code="PLATFORM · SUPPORT" title="支援" lead="公司老闆允許平台支援人員查看的授權。進入後只能查看，每一次查看都會記在該公司的稽核紀錄。">
      <button type="button" class="btn" data-testid="support-refresh" @click="load">重新整理</button>
    </PageHead>
    <p v-if="error" class="pf-error" role="alert" data-testid="support-error">{{ error }}</p>
    <section class="pf-section">
      <p v-if="loaded && !error && grants.length === 0" class="pf-empty" data-testid="support-empty">目前沒有可以進入的授權。</p>
      <table v-else-if="grants.length" class="pf-table" data-testid="support-grants">
        <caption class="sr-only">目前有效的支援授權</caption>
        <thead>
          <tr>
            <th scope="col">公司</th>
            <th scope="col">授權</th>
            <th scope="col">到期時間</th>
            <th scope="col"><span class="sr-only">操作</span></th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="g in grants" :key="g.id" :data-testid="`support-grant-${g.id}`">
            <td data-label="公司">{{ g.company_name }}</td>
            <td data-label="授權" class="num">#{{ g.id }}</td>
            <td data-label="到期時間">{{ formatDateTime(g.expires_at) }}</td>
            <td data-label="操作">
              <button
                type="button"
                class="btn btn--sm btn--primary"
                :disabled="entering !== null"
                :aria-label="`進入 ${g.company_name}（另開分頁）`"
                :data-testid="`support-enter-${g.id}`"
                @click="enter(g)"
              >
                {{ entering === g.id ? "開啟中…" : "進入" }}
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
</template>
