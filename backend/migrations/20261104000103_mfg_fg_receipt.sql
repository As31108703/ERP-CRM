-- +goose Up
-- +goose StatementBegin
-- 正式版製造（子專案 2 §5.9）：完工入庫單（FG）。一張只入一個工單的主件，沒有明細表；
-- 過帳時寫 fg_receipt 異動（主件入庫）與倒扣料的 issue 異動（doc_line_id 是 mfg_wo_material.id）。
-- 委外欄位（加工費以「元」記、供應商發票）由委外加工（Task 7）使用。

CREATE TABLE mfg_fg_receipt (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT,
    source_id UUID,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    posted_by UUID,
    posted_at TIMESTAMPTZ,
    voided_by UUID,
    voided_at TIMESTAMPTZ,
    void_reason TEXT,
    seq BIGSERIAL NOT NULL,
    work_order_id UUID NOT NULL,
    -- 草稿可以是 0（由已完工的工單建立時），過帳時必須大於 0
    qty NUMERIC(18, 4) NOT NULL CHECK (qty >= 0),
    labor_hours NUMERIC(10, 2) CHECK (labor_hours >= 0),
    warehouse_id UUID NOT NULL,
    -- 批號文字（草稿可空）；過帳時取得或建立批號並寫入 lot_id
    lot_no TEXT,
    expiry_date DATE,
    lot_id UUID,
    -- 委外加工費（元）
    fee_net BIGINT CHECK (fee_net >= 0),
    fee_tax_type TEXT CHECK (fee_tax_type IN ('taxable', 'zero_rated', 'exempt')),
    fee_tax BIGINT,
    fee_total BIGINT,
    supplier_invoice_no TEXT,
    supplier_invoice_date DATE,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK ((fee_net IS NULL) = (fee_tax_type IS NULL)),
    FOREIGN KEY (workspace_id, work_order_id) REFERENCES mfg_work_order (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX mfg_fg_receipt_list_idx ON mfg_fg_receipt (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX mfg_fg_receipt_wo_idx ON mfg_fg_receipt (workspace_id, work_order_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS mfg_fg_receipt;
-- +goose StatementEnd
