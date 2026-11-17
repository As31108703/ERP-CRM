-- +goose Up
-- +goose StatementBegin
-- 月結（子專案 3 Task 13）：鎖定當下的提醒摘要，以及「日後處理」的勾選紀錄。

-- close_note：鎖定時仍然存在的提醒（例如「客戶 好客商行 溢付 2,000 元…」），以「；」連接；
-- 重新開啟時清空。
ALTER TABLE acc_period ADD COLUMN close_note TEXT;

-- 月結第 1 步等提醒的「日後處理」勾選：note 是勾選當下的提醒文字，提醒內容改變（例如又多了
-- 一張草稿）時就不再算已勾選。重新開啟月份時刪除該月的勾選。
CREATE TABLE acc_close_ack (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'),
    step TEXT NOT NULL CHECK (char_length(step) BETWEEN 1 AND 50),
    note TEXT NOT NULL,
    acked_by UUID,
    acked_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, period, step)
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_close_ack;
ALTER TABLE acc_period DROP COLUMN IF EXISTS close_note;
-- +goose StatementEnd
