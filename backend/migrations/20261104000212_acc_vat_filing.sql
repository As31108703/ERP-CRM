-- +goose Up
-- +goose StatementBegin
-- 營業稅申報人資料（子專案 3 Task 19 修正波次 1）：401 申報書檔與進銷項媒體檔的表頭欄位
-- （作業要點附件六第 6、97–104 欄、附件五第 3–11 位）。都可以空白（還沒填時申報檔留空、
-- 營業稅第 6 步提醒）；格式由會計設定 API 檢查，這裡只擋明顯錯的值。
ALTER TABLE acc_company_setting
    ADD COLUMN vat_tax_registration_no TEXT CHECK (vat_tax_registration_no ~ '^[0-9]{9}$'),
    ADD COLUMN vat_county_code TEXT CHECK (vat_county_code ~ '^[A-Z]$'),
    ADD COLUMN vat_filer_mode TEXT CHECK (vat_filer_mode IN ('1', '2')),
    ADD COLUMN vat_filer_id TEXT CHECK (vat_filer_id ~ '^[A-Z0-9]{10}$'),
    ADD COLUMN vat_filer_name TEXT CHECK (char_length(vat_filer_name) BETWEEN 1 AND 12),
    ADD COLUMN vat_filer_phone_area TEXT CHECK (vat_filer_phone_area ~ '^[0-9]{1,4}$'),
    ADD COLUMN vat_filer_phone TEXT CHECK (vat_filer_phone ~ '^[0-9]{1,11}$'),
    ADD COLUMN vat_filer_phone_ext TEXT CHECK (vat_filer_phone_ext ~ '^[0-9]{1,5}$'),
    ADD COLUMN vat_agent_registration_no TEXT
        CHECK (char_length(vat_agent_registration_no) BETWEEN 1 AND 50);

-- 標記已申報時的進銷項媒體檔內容（已申報的期別下載這一份，不重新產生；重新開啟時清掉）
ALTER TABLE acc_vat_period ADD COLUMN media_snapshot BYTEA;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE acc_vat_period DROP COLUMN IF EXISTS media_snapshot;
ALTER TABLE acc_company_setting
    DROP COLUMN IF EXISTS vat_tax_registration_no,
    DROP COLUMN IF EXISTS vat_county_code,
    DROP COLUMN IF EXISTS vat_filer_mode,
    DROP COLUMN IF EXISTS vat_filer_id,
    DROP COLUMN IF EXISTS vat_filer_name,
    DROP COLUMN IF EXISTS vat_filer_phone_area,
    DROP COLUMN IF EXISTS vat_filer_phone,
    DROP COLUMN IF EXISTS vat_filer_phone_ext,
    DROP COLUMN IF EXISTS vat_agent_registration_no;
-- +goose StatementEnd
