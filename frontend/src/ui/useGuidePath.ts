import { useRouter } from "vue-router";
import { getMode } from "../api/client";
import type { GuideStepView } from "../api/types";
import { moduleOfKind, modulePath } from "../lib/records";
import { GUIDE_HOME, useGuideStore } from "../stores/guide";
import { useWorkspaceStore } from "../stores/workspace";

/**
 * 步驟要前往的頁面。模擬模式沿用 `guide.stepPath`（依紀錄種類與模組）。
 * 正式模式的 `kind` 是前端的路由名稱（例如 `erp-pur-orders`、`company-members`），直接以路由解析；
 * 不是路由名稱的種類（例如客戶）再依紀錄種類找模組頁，都沒有時回到首頁。
 */
export function useGuidePath(): (step: GuideStepView) => string {
  const router = useRouter();
  const guide = useGuideStore();
  const store = useWorkspaceStore();
  return (step) => {
    if (getMode() !== "production") return guide.stepPath(step);
    if (step.kind && router.hasRoute(step.kind)) return router.resolve({ name: step.kind }).path;
    const modules = store.companyView?.modules ?? [];
    const module = (step.kind !== null && moduleOfKind(step.kind, modules)) || step.module;
    return module && modules.includes(module) ? modulePath(module) : GUIDE_HOME;
  };
}

/** 目前頁面是否就是步驟的頁面；正式模式的單據頁（`/erp/.../<id>`）也算在清單頁底下。 */
export function onStepPage(stepPath: string, routePath: string): boolean {
  if (stepPath === routePath) return true;
  return getMode() === "production" && stepPath !== GUIDE_HOME && routePath.startsWith(`${stepPath}/`);
}
