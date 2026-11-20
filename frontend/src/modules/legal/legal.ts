import { ref } from "vue";
import { useRouter } from "vue-router";
import { ApiError, get } from "../../api/client";
import type { LegalDocBrief, LegalDocSummary } from "../../api/types";

/** 條款的 API（雲端正式模式；自架版與模擬模式 404）。 */
export const LEGAL_API = {
  list: "/api/v1/legal",
  document: (kind: string) => `/api/v1/legal/${encodeURIComponent(kind)}`,
} as const;

/** 條款公開頁的路由名稱（`/#/legal/{kind}`）。 */
export const LEGAL_ROUTE = "legal";

/** 409 `legal_acceptance_required` 的 `detail.documents`（要同意的文件與目前版本）；不是這個錯誤時 null。 */
export function requiredDocuments(err: unknown): LegalDocBrief[] | null {
  if (!(err instanceof ApiError) || err.code !== "legal_acceptance_required") return null;
  const detail = err.detail as { documents?: unknown } | undefined;
  return Array.isArray(detail?.documents) ? (detail.documents as LegalDocBrief[]) : null;
}

/**
 * 註冊頁與建立公司頁要同意的文件：`GET /api/v1/legal` 中 `scope` 相符的（後端決定哪些文件在哪裡同意）。
 * 沒有生效的文件時是空清單（不顯示勾選框）；讀不到時也是空清單，送出後若後端回 409 再以
 * `detail.documents` 補上（`replace`）。勾選狀態以「種類:版本」記，版本換了就要重新勾選。
 */
export function useLegalConsent(scope: LegalDocSummary["scope"]) {
  const router = useRouter();
  const documents = ref<LegalDocBrief[]>([]);
  const checked = ref<string[]>([]);

  async function load(): Promise<void> {
    try {
      const res = await get<{ documents: LegalDocSummary[] }>(LEGAL_API.list);
      replace((res.documents ?? []).filter((d) => d.scope === scope));
    } catch {
      // 自架版、模擬模式沒有這個端點；雲端版讀不到時由送出後的 409 補上
      replace([]);
    }
  }

  function replace(next: LegalDocBrief[]): void {
    documents.value = next;
    const keys = new Set(next.map(key));
    checked.value = checked.value.filter((k) => keys.has(k));
  }

  function key(doc: LegalDocBrief): string {
    return `${doc.kind}:${doc.version}`;
  }

  /** 還沒勾選的文件。 */
  function missing(): LegalDocBrief[] {
    return documents.value.filter((d) => !checked.value.includes(key(d)));
  }

  /** 條款公開頁的網址（新分頁開啟，不離開正在填的表單）。 */
  function href(kind: string): string {
    return router.resolve({ name: LEGAL_ROUTE, params: { kind } }).href;
  }

  return { documents, checked, load, replace, key, missing, href };
}
