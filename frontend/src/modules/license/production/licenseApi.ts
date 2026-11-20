import { get } from "../../../api/client";
import type { DiagnosticsPreview } from "../../../api/types";

/** 系統授權與診斷包（自架版）的路徑。 */
export const LICENSE_PATHS = {
  upload: "/api/v1/license/upload",
  diagnosticsPreview: "/api/v1/ops/diagnostics/preview",
  diagnostics: "/api/v1/ops/diagnostics",
  diagnosticsDownload: (token: string) => `/api/v1/ops/diagnostics/${encodeURIComponent(token)}`,
};

/** 診斷包下載的檔名。 */
export const DIAGNOSTICS_FILENAME = "診斷包.zip";
/** 讀檔前的大小防線（授權檔是幾 KB 的文字；格式與內容由後端驗證，這裡只避免把大檔讀進瀏覽器）。 */
export const LICENSE_FILE_MAX = 1024 * 1024;

export function fetchDiagnosticsPreview(): Promise<DiagnosticsPreview> {
  return get<DiagnosticsPreview>(LICENSE_PATHS.diagnosticsPreview);
}

/** 把選擇的授權檔讀成文字（沒有 `File.text` 的瀏覽器改用 FileReader）。 */
export function readLicenseFile(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(file);
  });
}
