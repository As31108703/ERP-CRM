-- +goose Up
-- +goose StatementBegin
-- 正式版單據的取號（子專案 2 §5.2）：(公司, 單據代碼, 年月) 一個計數器，
-- 以 INSERT … ON CONFLICT DO UPDATE … RETURNING 取號，取得後不回收。
-- 主檔編號（例如商品 P000001）用同一張表，年月固定為 '000000'。
CREATE TABLE doc_sequence (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    doc_code TEXT NOT NULL,
    yyyymm CHAR(6) NOT NULL,
    last_no INT NOT NULL CHECK (last_no >= 1),
    PRIMARY KEY (company_id, doc_code, yyyymm)
);

-- 正式版每家公司一列的設定（子專案 2 §5.3）：開帳日必須是某月 1 號
CREATE TABLE erp_company_setting (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    opening_date DATE NOT NULL CHECK (EXTRACT(day FROM opening_date) = 1),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 這個 migration 之前建立的公司：開帳日為建立當月 1 號（台北時間）
INSERT INTO erp_company_setting (company_id, opening_date)
SELECT id, date_trunc('month', created_at AT TIME ZONE 'Asia/Taipei')::date
FROM workspace
WHERE tax_id IS NOT NULL
ON CONFLICT (company_id) DO NOTHING;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS erp_company_setting;
DROP TABLE IF EXISTS doc_sequence;
-- +goose StatementEnd
