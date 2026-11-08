-- +goose Up
-- +goose StatementBegin
-- 期初餘額草稿（子專案 3 Task 5）：每家公司一列。lines 是使用者填的期初餘額
-- [{account_id, debit, credit}]；統制科目（應收、應付、其他應付、四種存貨）的列只當「使用者填的
-- 數字」保存，過帳時改用期初未沖項目與庫存期初開帳單的金額。開帳傳票本身在 acc_voucher
-- （kind = 'opening'、source_kind = 'opening'），狀態由傳票推得，這裡不另存。
CREATE TABLE acc_opening_draft (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    lines JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(lines) = 'array'),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 期初未沖項目（doc_kind = 'acc_opening'，沒有 origin_voucher_line_id）依公司查詢
CREATE INDEX acc_open_item_opening_idx
    ON acc_open_item (company_id, account_id)
    WHERE doc_kind = 'acc_opening' AND origin_voucher_line_id IS NULL;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS acc_open_item_opening_idx;
DROP TABLE IF EXISTS acc_opening_draft;
-- +goose StatementEnd
