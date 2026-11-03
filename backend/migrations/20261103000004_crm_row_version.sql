-- +goose Up
-- +goose StatementBegin
-- 正式模式的紀錄版本與封存（§5.6、§6）：
-- row_version 從 1 開始，每次更新、封存、還原加 1，前端以 If-Match-Record 帶回比對；
-- archived_at 不為 NULL 表示已封存（正式模式不提供刪除）。模擬模式不讀寫這兩個欄位，
-- 快照與備份格式不變。
ALTER TABLE crm_record
    ADD COLUMN row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    ADD COLUMN archived_at TIMESTAMPTZ;

-- 分頁讀取 GET /api/v1/crm/records：依 (updated_at DESC, id) 取下一頁
CREATE INDEX crm_record_page_idx ON crm_record (workspace_id, collection, updated_at DESC, id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS crm_record_page_idx;
ALTER TABLE crm_record DROP COLUMN IF EXISTS archived_at, DROP COLUMN IF EXISTS row_version;
-- +goose StatementEnd
