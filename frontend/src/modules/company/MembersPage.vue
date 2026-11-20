<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { get } from "../../api/client";
import type { CompanyInvitation, CompanyMember, MutationResult, RoleOption } from "../../api/types";
import { authErrorMessage } from "../../lib/authErrors";
import { formatDateTime } from "../../lib/format";
import { useAuthStore } from "../../stores/auth";
import { useWorkspaceStore } from "../../stores/workspace";
import PageHead from "../shared/PageHead.vue";
import { fieldOf, MEMBER_FIELDS } from "./fields";
import { COMPANY_API, rolesText, usePermissions } from "./production";

/**
 * 成員與權限：所有成員都看得到名單；老闆可以邀請、調整角色、移除成員與撤回邀請。
 * 公司至少要留一位老闆（後端 409 last_owner，這裡以白話說明）。
 * 角色名稱、說明與可以指派的角色都照後端（成員清單的 `role_options`、各列的 `role_labels`）。
 */
const store = useWorkspaceStore();
const auth = useAuthStore();
const { can } = usePermissions();

const members = ref<CompanyMember[]>([]);
const invitations = ref<CompanyInvitation[]>([]);
const loadError = ref("");
const error = ref("");
const notice = ref("");

const inviteEmail = ref("");
const inviteRoles = ref<string[]>([]);
const editing = ref<string | null>(null);
const editRoles = ref<string[]>([]);
const confirming = ref<string | null>(null);

const manage = computed(() => can("company:manage_members"));
/** 可以指派的角色（後端依部署決定：雲端版的記帳士只能經由事務所委任取得）。 */
const roles = ref<RoleOption[]>([]);
const emailField = fieldOf(MEMBER_FIELDS, "email");
const rolesField = fieldOf(MEMBER_FIELDS, "roles");

async function load(): Promise<void> {
  loadError.value = "";
  try {
    const res = await get<{ members: CompanyMember[]; role_options?: RoleOption[] }>(COMPANY_API.members);
    members.value = res.members ?? [];
    roles.value = res.role_options ?? [];
    invitations.value = manage.value ? ((await get<{ invitations: CompanyInvitation[] }>(COMPANY_API.invitations)).invitations ?? []) : [];
  } catch (err) {
    loadError.value = authErrorMessage(err);
  }
}
onMounted(load);

/** 邀請信因對方信箱這一小時的額度延後寄出（回應的 `mail_deferred`）時的說明。 */
const INVITE_MAIL_DEFERRED = "邀請已建立，但對方信箱這一小時收到太多邀請信，信件會稍後寄出；對方登入後也可以在『我的邀請』直接接受";

/** 寫入：失敗時在頁面上說明原因，成功後重新讀取名單。`done` 可以依回應決定說明。 */
async function write(method: "POST" | "PATCH" | "DELETE", path: string, body: unknown, done: string | ((res: MutationResult) => string)): Promise<boolean> {
  error.value = "";
  notice.value = "";
  const res = await store.run(method, path, body, { localError: true });
  if (res === null) {
    error.value = store.lastError ? authErrorMessage(store.lastError) : store.error;
    return false;
  }
  notice.value = typeof done === "function" ? done(res) : done;
  await load();
  return true;
}

async function invite(): Promise<void> {
  const email = inviteEmail.value.trim();
  if (!email) {
    error.value = `請填寫「${emailField.label}」。`;
    return;
  }
  if (inviteRoles.value.length === 0) {
    error.value = "請至少選一個角色。";
    return;
  }
  const ok = await write("POST", COMPANY_API.invite, { email, roles: [...inviteRoles.value] }, (res) =>
    res.mail_deferred ? `${INVITE_MAIL_DEFERRED}。` : `邀請信已寄到 ${email}，對方點信中的連結就能加入。`,
  );
  if (ok) {
    inviteEmail.value = "";
    inviteRoles.value = [];
  }
}

function startEdit(m: CompanyMember): void {
  confirming.value = null;
  editing.value = m.account_id;
  editRoles.value = [...m.roles];
}

async function saveRoles(m: CompanyMember): Promise<void> {
  if (editRoles.value.length === 0) {
    error.value = "請至少選一個角色。";
    return;
  }
  const ok = await write("PATCH", `${COMPANY_API.members}/${encodeURIComponent(m.account_id)}`, { roles: [...editRoles.value] }, `已更新 ${m.display_name || m.email} 的角色。`);
  if (ok) editing.value = null;
}

async function remove(m: CompanyMember): Promise<void> {
  confirming.value = null;
  await write("DELETE", `${COMPANY_API.members}/${encodeURIComponent(m.account_id)}`, {}, `已將 ${m.display_name || m.email} 移出公司。`);
}

async function revoke(inv: CompanyInvitation): Promise<void> {
  await write("DELETE", `${COMPANY_API.invitations}/${encodeURIComponent(inv.id)}`, {}, `已撤回寄給 ${inv.email} 的邀請。`);
}
</script>

<template>
  <div class="ppage" data-testid="page-members">
    <PageHead code="COMPANY · MEMBERS" title="成員與權限" lead="誰在這家公司、各自能做什麼。一個人可以同時有好幾個角色。" />
    <p v-if="loadError" class="ppage__error" role="alert">{{ loadError }}</p>
    <p v-if="error" class="ppage__error" role="alert" data-testid="members-error">{{ error }}</p>
    <p v-if="notice" class="ppage__ok" role="status" data-testid="members-notice">{{ notice }}</p>

    <section v-if="manage" class="ppage__section">
      <h2 class="ppage__section-title">邀請同事</h2>
      <form class="ppage__form" novalidate data-testid="invite-form" @submit.prevent="invite">
        <label class="field">
          <span class="field__label">{{ emailField.label }}</span>
          <input v-model="inviteEmail" type="email" autocomplete="off" maxlength="254" data-testid="invite-email" />
        </label>
        <fieldset class="ppage__checks">
          <legend>{{ rolesField.label }}</legend>
          <label v-for="r in roles" :key="r.value" class="ppage__check" :title="r.hint || undefined">
            <input v-model="inviteRoles" type="checkbox" :value="r.value" :data-testid="`invite-role-${r.value}`" />
            {{ r.label }}
          </label>
        </fieldset>
        <div class="ppage__actions">
          <button type="submit" class="btn btn--primary" :disabled="store.busy" data-testid="invite-submit">寄出邀請</button>
        </div>
      </form>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">成員（{{ members.length }}）</h2>
      <ul class="ppage__list" data-testid="members-list">
        <li v-for="m in members" :key="m.account_id" class="ppage__row" :data-testid="`member-${m.account_id}`">
          <div class="ppage__main">
            <span class="ppage__name">
              {{ m.display_name || m.email }}
              <span v-if="m.account_id === auth.account?.id" class="badge">你</span>
            </span>
            <span class="ppage__meta">{{ m.email }} · {{ formatDateTime(m.joined_at) }} 加入</span>
          </div>
          <template v-if="editing === m.account_id">
            <fieldset class="ppage__checks">
              <legend class="sr-only">{{ rolesField.label }}</legend>
              <label v-for="r in roles" :key="r.value" class="ppage__check" :title="r.hint || undefined">
                <input v-model="editRoles" type="checkbox" :value="r.value" :data-testid="`member-role-${m.account_id}-${r.value}`" />
                {{ r.label }}
              </label>
            </fieldset>
            <div class="ppage__actions">
              <button type="button" class="btn btn--primary btn--sm" :disabled="store.busy" :data-testid="`member-save-${m.account_id}`" @click="saveRoles(m)">儲存</button>
              <button type="button" class="btn btn--ghost btn--sm" @click="editing = null">取消</button>
            </div>
          </template>
          <template v-else>
            <span class="badge badge--accent">{{ rolesText(m) }}</span>
            <div v-if="manage" class="ppage__actions">
              <button type="button" class="btn btn--sm" :disabled="store.busy" :data-testid="`member-edit-${m.account_id}`" @click="startEdit(m)">調整角色</button>
              <button
                v-if="confirming !== m.account_id"
                type="button"
                class="btn btn--sm btn--ghost"
                :disabled="store.busy"
                :data-testid="`member-remove-${m.account_id}`"
                @click="confirming = m.account_id"
              >
                移出公司
              </button>
              <template v-else>
                <span class="ppage__meta">確定要移出？</span>
                <button type="button" class="btn btn--sm btn--danger" :disabled="store.busy" :data-testid="`member-remove-confirm-${m.account_id}`" @click="remove(m)">
                  確定移出
                </button>
                <button type="button" class="btn btn--sm btn--ghost" @click="confirming = null">先不要</button>
              </template>
            </div>
          </template>
        </li>
      </ul>
    </section>

    <section v-if="manage && invitations.length" class="ppage__section">
      <h2 class="ppage__section-title">等待加入的邀請</h2>
      <ul class="ppage__list">
        <li v-for="inv in invitations" :key="inv.id" class="ppage__row">
          <div class="ppage__main">
            <span class="ppage__name">{{ inv.email }}</span>
            <span class="ppage__meta">{{ rolesText(inv) }} · {{ formatDateTime(inv.expires_at) }} 前有效</span>
          </div>
          <button type="button" class="btn btn--sm btn--ghost" :disabled="store.busy" :data-testid="`invitation-revoke-${inv.id}`" @click="revoke(inv)">撤回</button>
        </li>
      </ul>
    </section>
  </div>
</template>

<style scoped src="./prod.css"></style>
