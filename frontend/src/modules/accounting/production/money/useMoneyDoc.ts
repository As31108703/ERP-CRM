import { computed, ref, shallowRef } from "vue";
import type { ApiError } from "../../../../api/client";
import type { DocOut } from "../../../../api/types";
import { useWorkspaceStore } from "../../../../stores/workspace";
import { getDoc } from "../../../shared/production/docApi";
import { asApiError } from "../components/accountingApi";

/**
 * 收款、付款、費用單的讀取與動作。按鈕只照後端給的 `next_action`／`secondary_actions`／`void`；
 * `secondary_actions` 中的 `update` 代表草稿可以修改（不是按鈕）。動作一律
 * `POST {base}/{id}/{verb}`，帶 `If-Match-Record: row_version`。
 */
export function useMoneyDoc<T extends DocOut>(base: string) {
  const store = useWorkspaceStore();
  const doc = shallowRef<T | null>(null);
  const loadError = ref<ApiError | null>(null);
  const error = ref<ApiError | null>(null);
  const notice = ref("");
  let seq = 0;

  async function load(id: string): Promise<void> {
    const mine = ++seq;
    loadError.value = null;
    try {
      const out = await getDoc<T>(base, id);
      if (mine === seq) doc.value = out;
    } catch (err) {
      if (mine === seq) loadError.value = asApiError(err, "讀不到這張單據，請稍後再試。");
    }
  }

  const actionsOf = (d: DocOut | null) => d?.secondary_actions ?? [];
  const editable = computed(() => actionsOf(doc.value as DocOut | null).some((a) => a.verb === "update"));
  /** 次要按鈕：去掉 `update`（修改表單）、`void`（作廢另有原因欄）與主要按鈕重複的。 */
  const secondary = computed(() => {
    const d = doc.value as DocOut | null;
    if (!d) return [];
    return actionsOf(d).filter((a) => a.verb !== "update" && a.verb !== "void" && a.verb !== d.next_action?.verb);
  });

  async function run(verb: string, label: string, body: Record<string, unknown> = {}): Promise<boolean> {
    const d = doc.value;
    if (!d || store.busy) return false;
    error.value = null;
    notice.value = "";
    const res = await store.run("POST", `${base}/${encodeURIComponent(d.id)}/${encodeURIComponent(verb)}`, body, { localError: true, recordVersion: d.row_version });
    if (res === null) {
      error.value = asApiError(store.lastError, store.error || "沒有成功，請再試一次。");
      return false;
    }
    notice.value = `已完成：${label}。`;
    await load(d.id);
    return true;
  }

  return { doc, loadError, error, notice, load, run, editable, secondary };
}
