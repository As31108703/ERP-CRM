<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import type { LogCarrier, LogToShip } from "../../../api/types";
import { usePermissions } from "../../company/production";
import ImportWizard from "../../shared/production/ImportWizard.vue";
import { erpErrorMessage } from "../../shared/production/errors";
import ConsignmentList from "./ConsignmentList.vue";
import { fetchToShip, TRACKING_IMPORT_KIND } from "./logisticsApi";
import ScanMode from "./ScanMode.vue";

/**
 * 宅配分頁：待出貨的宅配訂單（`GET /logistics/to-ship?group=home`），以及把物流商的託運單號帶回來的
 * 兩種方式（`logistics:write`）：「上傳單號檔」（檔案匯入框架，種類 `logistics_tracking`，參數
 * `{carrier}`）與「刷單號」（`ScanMode`）。先選方式，再選物流業者：選項與名稱是後端的
 * `GET /logistics/carriers`，單號檔只列 `tracking_file`、刷單號只列 `attachable` 的業者。
 * 下方是最近的宅配託運單（含官方貨態查詢頁連結）。
 */
const props = defineProps<{ carriers: LogCarrier[] }>();
const emit = defineEmits<{ changed: [] }>();
const { can } = usePermissions();

const rows = ref<LogToShip[]>([]);
const loaded = ref(false);
const error = ref("");
const carrier = ref("");
const mode = ref<"" | "file" | "scan">("");
const refreshToken = ref(0);

const carrierLabel = computed(() => props.carriers.find((c) => c.carrier === carrier.value)?.label ?? "");
/** 這個方式可以選的業者（後端旗標）。 */
const options = computed(() => props.carriers.filter((c) => (mode.value === "file" ? c.tracking_file : c.attachable)));

async function load(): Promise<void> {
  error.value = "";
  try {
    rows.value = await fetchToShip("home");
  } catch (err) {
    error.value = erpErrorMessage(err);
  } finally {
    loaded.value = true;
  }
}

function open(next: "file" | "scan"): void {
  mode.value = mode.value === next ? "" : next;
  // 換了方式：原本選的業者不在這個方式的清單裡就清掉
  if (!options.value.some((c) => c.carrier === carrier.value)) carrier.value = options.value.length === 1 ? options.value[0].carrier : "";
}

function attached(): void {
  refreshToken.value++;
  void load();
  emit("changed");
}

onMounted(() => void load());
</script>

<template>
  <div class="logp" data-testid="home-panel">
    <section v-if="can('logistics:write')" class="ppage__section">
      <h2 class="ppage__section-title">帶回託運單號</h2>
      <p class="ppage__lead">在黑貓、新竹等物流商的系統建好託運單後，把單號帶回來：一次很多張用「上傳單號檔」，邊包貨邊刷條碼用「刷單號」。</p>
      <div class="logp__bar">
        <div class="ppage__actions">
          <button type="button" class="btn" :class="{ 'btn--primary': mode === 'file' }" data-testid="home-upload" @click="open('file')">上傳單號檔</button>
          <button type="button" class="btn" :class="{ 'btn--primary': mode === 'scan' }" data-testid="home-scan" @click="open('scan')">刷單號</button>
        </div>
        <label v-if="mode" class="field logp__carrier">
          <span class="field__label">物流業者</span>
          <select v-model="carrier" data-testid="home-carrier">
            <option value="" disabled>請選擇</option>
            <option v-for="c in options" :key="c.carrier" :value="c.carrier">{{ c.label }}</option>
          </select>
        </label>
      </div>
      <p v-if="mode && !options.length" class="ppage__meta" data-testid="home-no-carrier">目前沒有可以用這個方式帶回單號的物流業者。</p>
      <ImportWizard v-if="mode === 'file' && carrier" :key="`file-${carrier}`" :kind="TRACKING_IMPORT_KIND" :params="{ carrier }" @done="attached" />
      <ScanMode v-if="mode === 'scan' && carrier" :key="`scan-${carrier}`" :carrier="carrier" :carrier-label="carrierLabel" @attached="attached" @close="mode = ''" />
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">待出貨的宅配訂單</h2>
      <p v-if="error" class="ppage__error" role="alert">{{ error }}</p>
      <p v-else-if="!loaded" class="ppage__meta" role="status">讀取中…</p>
      <p v-else-if="!rows.length" class="ppage__empty" data-testid="home-empty">目前沒有待出貨的宅配訂單。</p>
      <ul class="ppage__list">
        <li v-for="r in rows" :key="r.channel_order_id" class="ppage__row" :data-testid="`home-row-${r.channel_order_id}`">
          <span class="ppage__main">
            <span class="ppage__name">{{ r.external_order_id }}</span>
            <span class="ppage__meta">
              {{ r.account_label ?? "" }}<template v-if="r.sales_order.doc_no">・{{ r.sales_order.doc_no }}</template><template v-if="r.recipient_name">・{{ r.recipient_name }}</template><template v-if="r.cod_amount">・代收 {{ r.cod_amount.toLocaleString("en-US") }} 元</template>
            </span>
          </span>
        </li>
      </ul>
    </section>

    <section class="ppage__section">
      <h2 class="ppage__section-title">最近的宅配託運單</h2>
      <ConsignmentList group="home" show-tracking :refresh-token="refreshToken" @changed="load" />
    </section>
  </div>
</template>

<style scoped src="../../company/prod.css"></style>
<style scoped>
.logp {
  display: grid;
  gap: calc(var(--gap) * 1.25);
}
.logp__bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 16px;
  align-items: flex-end;
}
.logp__carrier {
  flex: 0 1 240px;
  min-width: 0;
}
@media (max-width: 760px) {
  .logp__carrier {
    flex-basis: 100%;
  }
}
</style>
