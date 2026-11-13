-- +goose Up
-- +goose StatementBegin
-- 營業稅期與大平台進項發票匯入（子專案 3 Task 18）。

-- 營業稅期（細部設計 §5.13）：period 是民國年＋期末月（例如 11512 代表 115 年 11–12 月），cycle 是
-- 準備時的申報週期。status：open（還沒準備；沒有這一列時也是 open）→ prepared（準備完成，
-- result_json 是計算結果快照）→ filed（已申報）。carry_forward_in 是上期累積留抵（第一期由使用者
-- 輸入，之後取上一期的 carry_forward_out）。filed_on／filed_at／filed_by／filing_ref／
-- settlement_voucher_id 由標記已申報寫入（Task 19）。
CREATE TABLE acc_vat_period (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'),
    cycle TEXT NOT NULL CHECK (cycle IN ('bimonthly', 'monthly')),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'prepared', 'filed')),
    carry_forward_in BIGINT CHECK (carry_forward_in >= 0),
    result_json JSONB,
    prepared_at TIMESTAMPTZ,
    prepared_by UUID,
    filed_on DATE,
    filed_at TIMESTAMPTZ,
    filed_by UUID,
    filing_ref TEXT CHECK (char_length(filing_ref) <= 100),
    settlement_voucher_id UUID,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, period),
    CHECK (status = 'open' OR result_json IS NOT NULL),
    CHECK ((status = 'filed') = (filed_at IS NOT NULL))
);

-- 大平台進項發票（財政部電子發票整合服務平台下載的進項檔）的每一張：以（賣方統編, 發票號碼）
-- 完全相等比對 acc_input_doc。status：matched（金額相符）、amount_mismatch（金額或稅額不同）、
-- not_in_books（帳上沒有）、rejected（不是我們的發票，reject_reason 必填）、linked（使用者或系統
-- 連到進項憑證：連進貨單、記為費用、平台手續費）。同一期同一張發票只有一列，再匯入時更新。
CREATE TABLE acc_input_import_row (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    batch_id UUID NOT NULL REFERENCES imp_batch (id),
    vat_period TEXT NOT NULL CHECK (vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'),
    seller_tax_id TEXT NOT NULL CHECK (seller_tax_id ~ '^[0-9]{8}$'),
    seller_name TEXT,
    invoice_no TEXT NOT NULL CHECK (invoice_no <> ''),
    invoice_date DATE NOT NULL,
    net BIGINT NOT NULL CHECK (net >= 0),
    tax BIGINT NOT NULL CHECK (tax >= 0),
    format_code TEXT,
    buyer_tax_id TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('matched', 'amount_mismatch', 'not_in_books', 'rejected', 'linked')
    ),
    input_doc_id UUID,
    reject_reason TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    -- 申報週期改變時整批換算期別（vat.periods.rebase_periods），唯一鍵延到交易結束才檢查
    CONSTRAINT acc_input_import_row_key UNIQUE (company_id, vat_period, seller_tax_id, invoice_no)
        DEFERRABLE INITIALLY IMMEDIATE,
    CHECK ((status = 'rejected') = (reject_reason IS NOT NULL)),
    FOREIGN KEY (company_id, input_doc_id) REFERENCES acc_input_doc (company_id, id)
);
CREATE INDEX acc_input_import_row_seller_idx
    ON acc_input_import_row (company_id, seller_tax_id, invoice_no);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_input_import_row;
DROP TABLE IF EXISTS acc_vat_period;
-- +goose StatementEnd
