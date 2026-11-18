-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 14：平台撥款報表的一次匯入（細部設計 §5.15「撥款報表進件」、§5.16）。預檢結果在
-- 檔案匯入框架的 imp_batch／imp_row；撥款明細本身由子專案 3 的 ingest_payout_statement 寫入
-- acc_payout_statement／acc_payout_line，本表不存明細，也沒有任何「已對帳」欄位。
-- results：確認時每份撥款資料的結果 [{statement_key, status, statement_id, mismatched_lines}]。
CREATE TABLE settlement_import (
    batch_id UUID PRIMARY KEY REFERENCES imp_batch (id),
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    channel_account_id UUID NOT NULL,
    results JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(results) = 'array'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);
CREATE INDEX settlement_import_workspace_idx
    ON settlement_import (workspace_id, channel_account_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS settlement_import;
-- +goose StatementEnd
