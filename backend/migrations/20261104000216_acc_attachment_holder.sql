-- +goose Up
-- +goose StatementBegin
-- 上傳過某個附件內容的帳號（子專案 3 final review M-5、Ruling FINAL-I2-expense）：
-- 同一家公司同一個內容只存一份，第二個人上傳同樣的檔案時拿到既有的 id。上傳本身證明他手上有
-- 這個檔案，所以他可以讀、可以掛到自己的單據；沒有上傳過、也看不到任何一張掛著它的單據的人不行。
CREATE TABLE acc_attachment_holder (
    company_id UUID NOT NULL,
    attachment_id UUID NOT NULL,
    account_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, attachment_id, account_id),
    FOREIGN KEY (company_id, attachment_id) REFERENCES acc_attachment (company_id, id)
        ON DELETE CASCADE
);
INSERT INTO acc_attachment_holder (company_id, attachment_id, account_id, created_at)
SELECT company_id, id, created_by, created_at FROM acc_attachment WHERE created_by IS NOT NULL
ON CONFLICT DO NOTHING;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_attachment_holder;
-- +goose StatementEnd
