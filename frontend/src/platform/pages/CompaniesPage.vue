<script setup lang="ts">
import { onMounted, ref, shallowRef } from "vue";
import { RouterLink } from "vue-router";
import { formatDateTime } from "../../lib/format";
import PageHead from "../../modules/shared/PageHead.vue";
import UsageCell from "./UsageCell.vue";
import { errorText, get, PLATFORM_API, type CollectionLabel, type CompaniesPage, type Option, type PlatformCompany } from "../platformApi";

/**
 * 公司清單（`companies.read`）：只有平台層的資料，欄位固定為名稱、統編、方案、狀態、成員數、用量、
 * 最後活動時間、建立時間（細部設計 §5.5.7），沒有任何業務資料。
 * 搜尋統編（數字前綴）或名稱、依狀態篩選；狀態選項與名稱、各集合的名稱都照登後端。每頁 50 家，「載入更多」接續。
 */
const items = shallowRef<PlatformCompany[]>([]);
const statusOptions = shallowRef<Option[]>([]);
const collections = shallowRef<CollectionLabel[]>([]);
const nextCursor = ref<string | null>(null);
const q = ref("");
const status = ref("");
const loading = ref(false);
const error = ref("");
let applied = { q: "", status: "" };

/** 最新一次讀取的序號：篩選改了又改時，只採用最後一次的結果。 */
let seq = 0;

async function load(more = false): Promise<void> {
  const mine = ++seq;
  loading.value = true;
  error.value = "";
  try {
    const page = await get<CompaniesPage>(PLATFORM_API.companies, {
      q: applied.q,
      status: applied.status,
      cursor: more ? nextCursor.value : null,
    });
    if (mine !== seq) return;
    items.value = more ? [...items.value, ...page.items] : page.items;
    nextCursor.value = page.next_cursor;
    statusOptions.value = page.status_options;
    collections.value = page.collections;
  } catch (err) {
    if (mine === seq) error.value = errorText(err);
  } finally {
    if (mine === seq) loading.value = false;
  }
}

function search(): void {
  applied = { q: q.value.trim(), status: status.value };
  void load();
}

onMounted(() => load());
</script>

<template>
  <div class="pf-page" data-testid="platform-companies">
    <PageHead code="PLATFORM · COMPANIES" title="公司" lead="所有公司的方案、狀態與用量。這裡看不到公司的業務資料。" />
    <form class="pf-filters" role="search" @submit.prevent="search">
      <label class="field">
        <span class="field__label">統編或公司名稱</span>
        <input v-model="q" type="search" maxlength="100" data-testid="companies-q" />
      </label>
      <label class="field">
        <span class="field__label">狀態</span>
        <select v-model="status" data-testid="companies-status">
          <option value="">全部</option>
          <option v-for="o in statusOptions" :key="o.value" :value="o.value">{{ o.label }}</option>
        </select>
      </label>
      <button type="submit" class="btn" :disabled="loading" data-testid="companies-search">查詢</button>
    </form>
    <p v-if="error" class="pf-error" role="alert" data-testid="companies-error">{{ error }}</p>

    <section class="pf-section">
      <p v-if="!loading && !error && items.length === 0" class="pf-empty" data-testid="companies-empty">沒有符合的公司。</p>
      <table v-else-if="items.length" class="pf-table" data-testid="companies-table">
        <caption class="sr-only">公司清單</caption>
        <thead>
          <tr>
            <th scope="col">名稱</th>
            <th scope="col">統編</th>
            <th scope="col">方案</th>
            <th scope="col">狀態</th>
            <th scope="col">成員數</th>
            <th scope="col">用量</th>
            <th scope="col">最後活動時間</th>
            <th scope="col">建立時間</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="c in items" :key="c.id" :data-testid="`company-row-${c.id}`">
            <td data-label="名稱">
              <RouterLink :to="{ name: 'company', params: { id: c.id } }">{{ c.name }}</RouterLink>
            </td>
            <td data-label="統編" class="num">{{ c.tax_id }}</td>
            <td data-label="方案">{{ c.plan_name ?? c.plan_code ?? "—" }}</td>
            <td data-label="狀態">{{ c.status_label ?? "—" }}</td>
            <td data-label="成員數" class="pf-num">{{ c.members }}</td>
            <td data-label="用量"><UsageCell :usage="c.usage" :collections="collections" /></td>
            <td data-label="最後活動時間">{{ formatDateTime(c.last_activity_at) }}</td>
            <td data-label="建立時間">{{ formatDateTime(c.created_at) }}</td>
          </tr>
        </tbody>
      </table>
      <button v-if="nextCursor" type="button" class="btn pf-more" :disabled="loading" data-testid="companies-more" @click="load(true)">
        {{ loading ? "讀取中…" : "載入更多" }}
      </button>
    </section>
  </div>
</template>
