import { docListPath } from "../../../shared/production/routes";

/** 只接受站內路徑（後端給的連結都是 `/erp/...`）；站外網址、`//` 開頭或不是字串的一律回 null（只顯示文字）。 */
export function inAppPath(v: unknown): string | null {
  const s = typeof v === "string" ? v.trim() : "";
  return s && s.startsWith("/") && !s.startsWith("//") ? s : null;
}

/**
 * 原因（月結沒通過的原因、錯誤的 `detail.reasons`）的連結：後端給的站內 `link`；沒有時依單據種類
 * （`kind`，例如業務草稿）連到那種單據的清單頁；都沒有就只顯示文字。工作流程卡片與錯誤框共用。
 */
export function reasonLink(r: { link?: unknown; kind?: unknown } | null | undefined): string | null {
  if (!r) return null;
  return inAppPath(r.link) ?? docListPath(typeof r.kind === "string" ? r.kind.trim() : null);
}
