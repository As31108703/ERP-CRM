-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 2：檔案匯入框架擴充。
-- - 背景寫入：checked → committing（已確認、等背景工作寫入）→ committed，失敗時 failed
--   （commit_error 記下 {code, message, row_no, params}；重新檢查後回到 checked）。
-- - Excel 97-2003（.xls）檔：encoding = 'xls'。
-- - template_id：範本隱藏頁 `_fields` A2 的範本種類（上傳時檢查是不是這一步的範本）。
-- - imp_row.created_ref：確認後這一列寫出的資料 id（搬遷資料可以追溯到檔案的哪一列）。
ALTER TABLE imp_batch DROP CONSTRAINT imp_batch_status_check;
ALTER TABLE imp_batch ADD CONSTRAINT imp_batch_status_check
    CHECK (status IN ('needs_mapping', 'checked', 'committing', 'committed', 'failed'));
ALTER TABLE imp_batch DROP CONSTRAINT imp_batch_encoding_check;
ALTER TABLE imp_batch ADD CONSTRAINT imp_batch_encoding_check
    CHECK (encoding IN ('utf-8', 'cp950', 'xlsx', 'xls'));
ALTER TABLE imp_batch ADD COLUMN commit_error JSONB;
ALTER TABLE imp_batch ADD COLUMN template_id TEXT;
ALTER TABLE imp_row ADD COLUMN created_ref UUID;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE imp_row DROP COLUMN IF EXISTS created_ref;
ALTER TABLE imp_batch DROP COLUMN IF EXISTS template_id;
ALTER TABLE imp_batch DROP COLUMN IF EXISTS commit_error;
UPDATE imp_batch SET status = 'checked' WHERE status IN ('committing', 'failed');
DELETE FROM imp_batch WHERE encoding = 'xls';
ALTER TABLE imp_batch DROP CONSTRAINT imp_batch_encoding_check;
ALTER TABLE imp_batch ADD CONSTRAINT imp_batch_encoding_check
    CHECK (encoding IN ('utf-8', 'cp950', 'xlsx'));
ALTER TABLE imp_batch DROP CONSTRAINT imp_batch_status_check;
ALTER TABLE imp_batch ADD CONSTRAINT imp_batch_status_check
    CHECK (status IN ('needs_mapping', 'checked', 'committed'));
-- +goose StatementEnd
