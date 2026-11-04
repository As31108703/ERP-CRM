import { PROD_HEALTH, session } from "./authHarness";
import { json } from "./overviewHarness";
import { C1, roleView } from "./prodHarness";

export const MODS = ["crm", "inventory", "purchasing", "sales"];

/** 正式模式、公司擁有者，加上各單據頁都會用到的基本請求。 */
export function base(role: Parameters<typeof roleView>[0] = "owner", over: Record<string, unknown> = {}) {
  return {
    "/api/health": PROD_HEALTH,
    "/api/v1/auth/me": session(),
    "/api/v1/workspace/view": roleView(role, C1, "csrf-view", MODS),
    ...over,
  };
}

export const err = (status: number, code: string, message: string, detail?: Record<string, unknown>) => () =>
  json(status, { error: { code, message, ...(detail ? { detail } : {}) } });

/** 單據輸出的共同鍵；各測試只覆寫自己關心的欄位。 */
export function docOut(kind: string, id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    kind,
    doc_no: `${kind.toUpperCase()}-202611-0001`,
    doc_date: "2026-11-05",
    status: "draft",
    row_version: 3,
    notes: null,
    lines: [],
    flow: [],
    void: { allowed: true, reason: null, alternative: null },
    next_action: null,
    ...over,
  };
}
