import type { Guide, GuideStepView } from "../api/types";

/**
 * 只完成了開店設定（還沒有跑過任何業務流程）：選流程階段，或沒有可用流程而直接 done
 * （後端此時 flow 為 null、flow_total 為 0）。依資料判斷，不看文案。
 */
export function setupOnly(g: Guide): boolean {
  return g.stage === "choose" || (g.stage === "done" && (g.flow === null || g.flow_total === 0));
}

/** 第一段結束的文案；首頁里程碑、提示列與結束卡片共用這一份。 */
export const SETUP_COMPLETE = "開店設定完成";

/** 第一段已完成、第二段尚在進行（選流程或跑流程）：首頁顯示「開店設定完成」里程碑。 */
export function setupFinished(g: Guide): boolean {
  return g.stage === "choose" || g.stage === "flow";
}

/** 段落完成時的標題：只完成開店設定，或真的跑完一條流程。 */
export function completionHeading(g: Guide): string {
  return setupOnly(g) ? SETUP_COMPLETE : "你完成了一筆完整交易";
}

/** 步驟在所屬段落內的位置：「第 n 步／共 m 步」的 n 與 m 依當前段落計算。 */
export function stepPosition(g: Guide, step: GuideStepView): { n: number; m: number } {
  const same = g.steps.filter((s) => s.stage === step.stage);
  return { n: same.findIndex((s) => s.id === step.id) + 1, m: same.length };
}
