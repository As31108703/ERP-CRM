-- +goose Up
-- +goose StatementBegin
-- 子專案 4 Task 13：每日字軌比對、存證確認與開立 API 的記錄。
-- - einvoice_reconcile_run：每家公司每天一列（同一天重跑時更新這一列）。ok 是加值中心每段字軌的
--   已用張數與系統內號碼落在該段的發票數（含作廢、註銷；不含外部登錄與撤回）全部相符；detail 是
--   `{periods, ranges: [{period, track, start_no, end_no, provider_used, system_count}], mismatches:
--   [白話句子]}`。比對紀錄不是發票：跟著公司一起刪除。
-- - einvoice(company_id, issued_at)：401 與比對依開立時間找發票（Task 12 修正回合 M-2）。
-- - einvoice.issue_api：這張發票是經加值中心的哪一支 API 開出的（綠界：b2c 或 b2b_storage；模擬
--   加值中心沒有）。之後的作廢、折讓與查詢走同一支 API，不依當下的設定判斷（T5／T6 RM-3）。
--   開立時與號碼一起寫入；不在 einvoice_guard 的鎖定欄位內，但只由開立結果寫入。既有的綠界系統
--   發票都是 B2C API 開出的（之前從未開啟 B2B 存證），回填 'b2c'，之後改設定也不會改走錯端點。
-- - einvoice_allowance.stored_at：折讓的存證確認時間（存證確認的週期工作寫入；折讓作廢被退件時
--   依它回到 stored，T5 M-5）。
-- - einvoice.recorded_at、einvoice_allowance.recorded_at：系統記下開立結果（號碼、開立時間）的時間。
--   送出後沒有確定結果、申報之後才查到已開出的發票與折讓，開立時間落在已申報的營業稅期，
--   需要處理清單依它提醒（Task 13 c3）。既有資料是 NULL（視為開立當下就記下）。
-- - einvoice.store_checked_at、einvoice_allowance.store_checked_at：存證確認的掃描最後一次排入查詢的
--   時間。掃描每家公司各取一定張數、沒查過的優先、查過的依這個時間往後排，一家公司卡住不會
--   擋住其他公司（T13 RR-I1）。
-- - einvoice_unstored_idx、einvoice_allowance_unstored_idx：存證確認的掃描只看 `issued`（部分索引，
--   依公司、上次查詢時間、開立時間排序）；einvoice_allowance_status_idx：需要處理清單依狀態找
--   折讓；einvoice_allowance_issued_at_idx：已申報期別依開立時間找折讓（T13 RR-I2）。
CREATE TABLE einvoice_reconcile_run (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    run_on DATE NOT NULL,
    ok BOOLEAN NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, run_on)
);

CREATE INDEX einvoice_issued_at_idx ON einvoice (company_id, issued_at);

ALTER TABLE einvoice ADD COLUMN issue_api TEXT CHECK (issue_api IS NULL OR issue_api <> '');
ALTER TABLE einvoice_allowance ADD COLUMN stored_at TIMESTAMPTZ;
ALTER TABLE einvoice ADD COLUMN recorded_at TIMESTAMPTZ;
ALTER TABLE einvoice_allowance ADD COLUMN recorded_at TIMESTAMPTZ;
ALTER TABLE einvoice ADD COLUMN store_checked_at TIMESTAMPTZ;
ALTER TABLE einvoice_allowance ADD COLUMN store_checked_at TIMESTAMPTZ;

UPDATE einvoice SET issue_api = 'b2c'
WHERE origin = 'system' AND provider = 'ecpay' AND number IS NOT NULL AND issue_api IS NULL;

CREATE INDEX einvoice_unstored_idx
ON einvoice (company_id, store_checked_at NULLS FIRST, issued_at, id)
WHERE status = 'issued' AND origin = 'system';
CREATE INDEX einvoice_allowance_unstored_idx
ON einvoice_allowance (company_id, store_checked_at NULLS FIRST, issued_at, id)
WHERE status = 'issued';
CREATE INDEX einvoice_allowance_status_idx ON einvoice_allowance (company_id, status);
CREATE INDEX einvoice_allowance_issued_at_idx ON einvoice_allowance (company_id, issued_at);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：比對紀錄、開立 API、存證與記錄時間會遺失；回退後再升級時
-- issue_api 只回填綠界系統發票的 b2c。
DROP INDEX IF EXISTS einvoice_allowance_issued_at_idx;
DROP INDEX IF EXISTS einvoice_allowance_status_idx;
DROP INDEX IF EXISTS einvoice_allowance_unstored_idx;
DROP INDEX IF EXISTS einvoice_unstored_idx;
ALTER TABLE einvoice_allowance DROP COLUMN IF EXISTS store_checked_at;
ALTER TABLE einvoice DROP COLUMN IF EXISTS store_checked_at;
ALTER TABLE einvoice_allowance DROP COLUMN IF EXISTS recorded_at;
ALTER TABLE einvoice DROP COLUMN IF EXISTS recorded_at;
ALTER TABLE einvoice_allowance DROP COLUMN IF EXISTS stored_at;
ALTER TABLE einvoice DROP COLUMN IF EXISTS issue_api;
DROP INDEX IF EXISTS einvoice_issued_at_idx;
DROP TABLE IF EXISTS einvoice_reconcile_run;
-- +goose StatementEnd
