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
--   開立時與號碼一起寫入；不在 einvoice_guard 的鎖定欄位內，但只由開立結果寫入。
-- - einvoice_allowance.stored_at：折讓的存證確認時間（存證確認的週期工作寫入；折讓作廢被退件時
--   依它回到 stored，T5 M-5）。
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
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE einvoice_allowance DROP COLUMN IF EXISTS stored_at;
ALTER TABLE einvoice DROP COLUMN IF EXISTS issue_api;
DROP INDEX IF EXISTS einvoice_issued_at_idx;
DROP TABLE IF EXISTS einvoice_reconcile_run;
-- +goose StatementEnd
