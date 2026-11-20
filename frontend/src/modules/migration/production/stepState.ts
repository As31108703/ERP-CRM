import type { MigrationBatch, MigrationStep } from "../../../api/types";

/** 訊號燈的顏色與文字（文字一定同時顯示，不只靠顏色）。 */
export interface SignalState {
  tone: "ok" | "warn" | "danger" | "info" | "idle";
  label: string;
}

/** 步驟狀態（後端 `status`）的顯示。 */
export function stepState(step: Pick<MigrationStep, "status">): SignalState {
  switch (step.status) {
    case "done":
      return { tone: "ok", label: "完成" };
    case "skipped":
      return { tone: "idle", label: "已略過" };
    case "locked":
      return { tone: "idle", label: "還沒開放" };
    default:
      return { tone: "info", label: "還沒做" };
  }
}

/**
 * 匯入批次狀態的顯示。寫入失敗只是提醒（整批沒有寫入任何資料；裁定 I-3），用黃色；
 * 作廢重匯的批次標「已作廢」。
 */
export function batchState(b: Pick<MigrationBatch, "status" | "voided">): SignalState {
  if (b.voided) return { tone: "idle", label: "已作廢" };
  switch (b.status) {
    case "committed":
      return { tone: "ok", label: "已匯入" };
    case "committing":
      return { tone: "info", label: "匯入中" };
    case "failed":
      return { tone: "warn", label: "寫入失敗，沒有寫入資料" };
    case "needs_mapping":
      return { tone: "info", label: "還要設定欄位" };
    default:
      return { tone: "info", label: "已檢查，還沒確認" };
  }
}
