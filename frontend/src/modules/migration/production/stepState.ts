import type { MigrationBatch, MigrationStep } from "../../../api/types";

/**
 * 訊號燈的顏色與文字（文字一定同時顯示，不只靠顏色）。文字一律是後端的 `status_label`
 * （前端不另存狀態名稱表；後端沒給時照原樣顯示狀態代碼），這裡只決定顏色。
 */
export interface SignalState {
  tone: "ok" | "warn" | "danger" | "info" | "idle";
  label: string;
}

const STEP_TONES: Record<string, SignalState["tone"]> = { done: "ok", skipped: "idle", locked: "idle" };

export function stepState(step: Pick<MigrationStep, "status" | "status_label">): SignalState {
  return { tone: STEP_TONES[step.status] ?? "info", label: step.status_label || step.status };
}

/** 寫入失敗只是提醒（整批沒有寫入任何資料；裁定 I-3），用黃色；作廢的批次是灰色。 */
const BATCH_TONES: Record<string, SignalState["tone"]> = { committed: "ok", failed: "warn" };

export function batchState(b: Pick<MigrationBatch, "status" | "status_label" | "voided">): SignalState {
  return { tone: b.voided ? "idle" : (BATCH_TONES[b.status] ?? "info"), label: b.status_label || b.status };
}
