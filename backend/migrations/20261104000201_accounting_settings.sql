-- +goose Up
-- +goose StatementBegin
-- 會計模組每家公司一列的設定（子專案 3 Task 1）。啟用 accounting 的公司在建立時由掛鉤
-- "erp.accounting" 在同一個交易寫入；之前建立的公司沒有啟用 accounting，不補資料。
-- coa_template：建立當月（台北時間）的年度 ≤ 2027 為 tw-112，≥ 2028 為 tw-117，之後不自動變更。
-- fiscal_start_month：會計年度從哪個月 1 號開始（12 個月）。
-- vat_cycle：營業稅申報週期，每兩個月一期或（零稅率營業人申請）每月一期。
CREATE TABLE acc_company_setting (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    coa_template TEXT NOT NULL CHECK (coa_template IN ('tw-112', 'tw-117')),
    fiscal_start_month SMALLINT NOT NULL DEFAULT 1
        CHECK (fiscal_start_month BETWEEN 1 AND 12),
    vat_cycle TEXT NOT NULL DEFAULT 'bimonthly' CHECK (vat_cycle IN ('bimonthly', 'monthly')),
    require_review_before_close BOOLEAN NOT NULL DEFAULT false,
    opening_skipped BOOLEAN NOT NULL DEFAULT false,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_company_setting;
-- +goose StatementEnd
