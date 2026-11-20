-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 16：自架版的升級紀錄（`python -m src.cli upgrade`，細部設計 §5.4.3）。
--
-- 每次升級一列（升級時先備份、確認備份可讀，再套用 migration 並驗證）：
-- - from_version／to_version：升級前後的 goose 版本；
-- - release：映像的發行版本（`src/version.py` 的 RELEASE）；
-- - backup_file：升級前備份的實際路徑（失敗時印出的還原指令用的就是它）；
-- - status：running（進行中）、ok（完成）、failed（失敗，正式模式拒絕啟動）、
--   restored（維運人員用備份還原後以 `upgrade --mark-restored` 標記）；
-- - checks：驗證結果（只有代碼、是否通過與計數，不含名稱或個資）；
-- - message：給維運人員看的說明，不含任何密碼或連線字串。
-- 這張表在 migration 套用後才存在：從更早的版本升級時，前置檢查與備份階段的失敗不會留下紀錄
-- （那時資料庫沒有變更）。
CREATE TABLE app_upgrade_log (
    id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NULL,
    from_version BIGINT NOT NULL,
    to_version BIGINT NULL,
    release TEXT NOT NULL,
    backup_file TEXT NULL,
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'restored')),
    checks JSONB NOT NULL DEFAULT '[]'::jsonb,
    message TEXT NULL
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS app_upgrade_log;
-- +goose StatementEnd
