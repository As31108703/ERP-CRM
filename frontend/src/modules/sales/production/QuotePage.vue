<script setup lang="ts">
import { ref } from "vue";
import { RouterLink } from "vue-router";
import type { DocOut } from "../../../api/types";
import { useWorkspaceStore } from "../../../stores/workspace";
import type { DocConfig } from "../../shared/production/docConfig";
import DocWorkbench from "../../shared/production/DocWorkbench.vue";
import { DATE_FIELD, NOTES_FIELD, PRICE_COLUMN, QTY_COLUMN } from "../../shared/production/docColumns";
import { erpErrorMessage } from "../../shared/production/errors";

const cfg: DocConfig = {
  base: "/api/v1/sales/quotes",
  kind: "sal_quote",
  title: "報價單",
  path: "/erp/sales/quotes",
  writePermission: "sales:write",
  headerFields: [
    { key: "customer_id", label: "客戶", type: "customer", required: true },
    DATE_FIELD,
    { key: "valid_until", label: "有效期限", type: "date" },
    { key: "payment_terms", label: "付款方式", type: "select", options: [{ value: "cash", label: "現金／當場付清" }, { value: "monthly", label: "月結" }] },
    { key: "price_includes_tax", label: "單價已含稅", type: "checkbox", sendIfChanged: true, hint: "不改的話，依對方的交易資料決定。" },
    { key: "order_discount", label: "整張折扣（元）", type: "number" },
    NOTES_FIELD,
  ],
  columns: [QTY_COLUMN, PRICE_COLUMN],
  priceField: "unit_price_minor",
  keepKeys: ["description", "tax_type", "discount_pct", "discount_minor", "remove_rule"],
  allowFraction: true,
  priceRules: true,
  verbNavigate: { to_order: "/erp/sales/orders", revise: "/erp/sales/quotes" },
};

const store = useWorkspaceStore();
const lostReason = ref("");
const dealError = ref("");
const dealDismissed = ref(false);

/** 商機改為「未成交」：只在使用者確認後才送出，失單一定要有原因。 */
async function markLost(doc: DocOut, reload: () => Promise<void>): Promise<void> {
  dealError.value = "";
  const version = Number(doc.deal_row_version);
  if (doc.deal_row_version === undefined || doc.deal_row_version === null || !Number.isInteger(version)) {
    dealError.value = "讀不到這個商機的最新版本，請重新整理頁面後再試。";
    return;
  }
  if (!lostReason.value.trim()) {
    dealError.value = "請寫下未成交的原因。";
    return;
  }
  const res = await store.run("PATCH", `/api/v1/crm/deals/${encodeURIComponent(String(doc.deal_id))}`, { status: "lost", lost_reason: lostReason.value.trim() }, { localError: true, recordVersion: version });
  if (res === null) {
    dealError.value = store.lastError ? erpErrorMessage(store.lastError) : store.error;
    return;
  }
  dealDismissed.value = true;
  await reload();
}
</script>

<template>
  <DocWorkbench :cfg="cfg" lead="給客戶的報價。送出後客戶接受就能轉成訂單；過了有效期限要先另存新版。">
    <template #header-extra="{ doc, reload, canWrite }">
      <div v-if="canWrite && doc && doc.suggest_deal_lost === true && doc.deal_id && !dealDismissed" class="erp-void" role="status" data-testid="deal-lost-prompt">
        <p>這個商機的報價都已被拒絕或過期。要把商機改為「未成交」嗎？</p>
        <label class="field"><span class="field__label">未成交的原因 *</span><input v-model="lostReason" type="text" maxlength="200" data-testid="deal-lost-reason" /></label>
        <p v-if="dealError" class="ppage__error" role="alert" data-testid="deal-lost-error">{{ dealError }}</p>
        <div class="ppage__actions">
          <button type="button" class="btn btn--primary" :disabled="store.busy" data-testid="deal-lost-confirm" @click="markLost(doc, reload)">改為未成交</button>
          <button type="button" class="btn btn--ghost" data-testid="deal-lost-dismiss" @click="dealDismissed = true">先不要</button>
        </div>
      </div>
    </template>
    <template #actions="{ doc, run, errorCode, busy, canWrite }">
      <div v-if="doc && (errorCode === 'quote_expired' || doc.status === 'expired')" class="erp-void" data-testid="quote-expired">
        <p>這張報價已經過了有效期限，不能直接接受。請「另存新版」並延長有效期限，再請客戶確認。</p>
        <button v-if="canWrite && doc.next_action?.verb !== 'revise'" type="button" class="btn" :disabled="busy" data-testid="verb-revise" @click="run('revise')">另存新版</button>
      </div>
      <RouterLink v-if="doc && doc.status !== 'draft'" :to="`/erp/sales/quotes/${encodeURIComponent(doc.id)}/print`" class="btn btn--ghost" data-testid="quote-print-link">列印／另存 PDF</RouterLink>
    </template>
  </DocWorkbench>
</template>
