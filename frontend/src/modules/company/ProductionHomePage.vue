<script setup lang="ts">
import { computed } from "vue";
import { RouterLink } from "vue-router";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import { rolesText, usePermissions } from "./production";

/** 正式模式的公司首頁：目前公司、我的角色，以及依權限列出的常用入口。 */
const auth = useAuthStore();
const store = useWorkspaceStore();
const { can } = usePermissions();

const company = computed(() => store.companyView?.company ?? null);
const roles = computed(() => rolesText(store.companyView?.roles ?? []));

interface Shortcut {
  to: string;
  title: string;
  text: string;
}

const shortcuts = computed<Shortcut[]>(() => {
  const out: Shortcut[] = [];
  if (store.companyView?.modules.includes("crm") && can("crm:read")) {
    out.push({ to: "/m/crm", title: "客戶管理", text: can("crm:write") ? "新增、修改客戶與聯絡人" : "查看客戶與聯絡人" });
  }
  if (can("company:read")) out.push({ to: "/company/members", title: "成員與權限", text: can("company:manage_members") ? "邀請同事、調整角色" : "看看誰在這家公司" });
  if (auth.isCloud && can("company:manage_engagements")) out.push({ to: "/company/engagements", title: "委任記帳", text: "邀請記帳事務所幫你記帳" });
  if (can("audit:read")) out.push({ to: "/company/audit", title: "操作紀錄", text: "誰在什麼時候改了什麼" });
  if (can("company:read")) out.push({ to: "/company", title: "公司資料", text: "名稱、統一編號與產業" });
  return out;
});
</script>

<template>
  <div class="ppage" data-testid="page-production-home">
    <PageHead
      code="HOME"
      :title="company ? company.name : '首頁'"
      :lead="`${auth.account?.display_name || '你好'}，你在這家公司的角色是${roles || '成員'}。`"
    />
    <section class="ppage__section">
      <h2 class="ppage__section-title">常用功能</h2>
      <ul class="home__grid">
        <li v-for="s in shortcuts" :key="s.to">
          <RouterLink :to="s.to" class="home__card">
            <strong>{{ s.title }}</strong>
            <span class="ppage__meta">{{ s.text }}</span>
          </RouterLink>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="./prod.css"></style>
<style scoped>
.home__grid {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  gap: 10px;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 220px), 1fr));
}
.home__card {
  display: grid;
  gap: 4px;
  height: 100%;
  padding: 14px 16px;
  color: var(--ink);
  text-decoration: none;
  border: 1px solid var(--line-strong);
  border-radius: var(--radius-sm);
  background: var(--bg-deep);
  transition: border-color var(--motion-fast);
}
.home__card:hover,
.home__card:focus-visible {
  border-color: var(--accent);
}
</style>
