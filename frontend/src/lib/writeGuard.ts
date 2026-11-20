import { computed, toValue, type ComputedRef, type MaybeRefOrGetter } from "vue";
import { useAuthStore } from "../stores/auth";
import { useLimitsStore } from "../stores/limits";

/** 支援模式的寫入按鈕說明（平台支援人員只能查看）。 */
export const SUPPORT_WRITE_BLOCKED = "平台支援人員檢視中，只能查看，不能新增、修改或刪除";

export interface WriteGuardOptions {
  /**
   * 這個操作在唯讀期間仍然可以做（方案與帳單、匯出、個資、支援授權、授權檔；preflight R-30）。
   * 支援模式一律不能寫入，不受這個選項影響。
   */
  allowedWhenReadOnly?: MaybeRefOrGetter<boolean | undefined>;
}

export interface WriteGuard {
  disabled: ComputedRef<boolean>;
  /** 停用的原因（給按鈕的 `title` 與畫面上的說明）；可以寫入時為 null。 */
  reason: ComputedRef<string | null>;
}

/**
 * 寫入按鈕的共用停用規則（preflight R-30）：來源是 `/api/v1/limits` 的 `write_allowed`（原因照登後端的
 * `message`）與支援模式。`src/ui` 的送出、新增類按鈕（`FormDialog`、指令列的快速新增）自動套用，
 * 不逐頁修改；各模組自己的按鈕仍由後端回覆唯讀訊息（U-1）。
 */
export function useWriteGuard(options: WriteGuardOptions = {}): WriteGuard {
  const auth = useAuthStore();
  const limits = useLimitsStore();
  const reason = computed<string | null>(() => {
    if (auth.isSupport) return SUPPORT_WRITE_BLOCKED;
    if (toValue(options.allowedWhenReadOnly)) return null;
    return limits.readOnlyMessage;
  });
  const disabled = computed(() => reason.value !== null);
  return { disabled, reason };
}
