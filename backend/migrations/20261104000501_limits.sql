-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 1：方案與授權的限制介面（`src/platform/limits.py`）。
--
-- - company_write_rate：每家公司每分鐘的寫入命令數（方案的 `rate_limit_per_minute`，計畫裁定 7）。
--   命令管線在公司列鎖內以 INSERT … ON CONFLICT DO UPDATE 計數；60 秒的固定視窗，
--   `window_start` 是目前視窗的開始。只有方案或授權來源存在時才計數，系統身分與偏好命令不計。
--   作業紀錄，不是業務資料；公司刪除時一併刪除。
CREATE TABLE company_write_rate (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    window_start TIMESTAMPTZ NOT NULL,
    count INT NOT NULL CHECK (count >= 0)
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS company_write_rate;
-- +goose StatementEnd
