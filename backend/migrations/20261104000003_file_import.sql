-- +goose Up
-- +goose StatementBegin
-- 檔案匯入框架（子專案 2 §5.18 第 4 項）。

-- 公司已存的匯入格式：同一種匯入、同一個表頭（正規化後的 sha256）記住欄位位置、表頭列號與
-- 列舉欄位的值設定（例如門市付款方式）。這是檔案結構設定，不是比對資料用的別名表
CREATE TABLE imp_format (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    header_hash CHAR(64) NOT NULL,
    header_row INT NOT NULL CHECK (header_row >= 0),
    mapping JSONB NOT NULL,
    enum_values JSONB NOT NULL,
    updated_by UUID,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, kind, header_hash)
);

-- 一次上傳的預檢暫存：needs_mapping → checked → committed。
-- 未確認的批次保留 7 天（由 imports.purge 清除）；確認後清掉原檔（file_data），
-- 確認超過 7 天後再清掉它的列（批次保留給同檔提示）
CREATE TABLE imp_batch (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('needs_mapping', 'checked', 'committed')),
    file_name TEXT NOT NULL,
    file_sha256 CHAR(64) NOT NULL,
    file_data BYTEA,
    encoding TEXT NOT NULL CHECK (encoding IN ('utf-8', 'cp950', 'xlsx')),
    header_row INT NOT NULL CHECK (header_row >= 0),
    headers JSONB NOT NULL,
    mapping JSONB NOT NULL,
    enum_values JSONB NOT NULL,
    params JSONB NOT NULL,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    committed_by UUID,
    committed_at TIMESTAMPTZ,
    commit_result TEXT
);
CREATE INDEX imp_batch_file ON imp_batch (company_id, file_sha256, created_at);
CREATE INDEX imp_batch_pending ON imp_batch (created_at) WHERE status <> 'committed';

-- 批次的每一列：原始儲存格、正規化後的值、預檢等級、問題代碼與參數、是否略過。
-- level 在批次還需要設定欄位（needs_mapping）時為空
CREATE TABLE imp_row (
    batch_id UUID NOT NULL REFERENCES imp_batch (id) ON DELETE CASCADE,
    row_no INT NOT NULL CHECK (row_no >= 1),
    raw JSONB NOT NULL,
    -- XLSX 數字儲存格的欄序（Excel 日期序號只認這些欄）
    numeric_cols JSONB NOT NULL DEFAULT '[]',
    "values" JSONB NOT NULL,
    level TEXT CHECK (level IN ('ok', 'warning', 'error', 'existing')),
    code TEXT,
    params JSONB NOT NULL,
    skipped BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (batch_id, row_no)
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS imp_row;
DROP TABLE IF EXISTS imp_batch;
DROP TABLE IF EXISTS imp_format;
-- +goose StatementEnd
