-- +goose Up
-- +goose StatementBegin
-- 採購（子專案 2 §5.5）：採購單、進貨單、進貨退出單。
-- 明細共同欄位：qty 是輸入單位的數量，unit 是輸入單位（stock 庫存單位｜purchase 採購單位），
-- stock_qty 是換算後的庫存數量；unit_price_minor 是每輸入單位的單價（依表頭 price_includes_tax）。
-- 供應商 supplier_id 指向 crm_record（collection = 'suppliers'），與交易資料相同不設外鍵。

-- 採購單（PO）
CREATE TABLE pur_order (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'draft', 'confirmed', 'partially_received', 'received', 'closed', 'voided'
    )),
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
    supplier_id UUID NOT NULL,
    price_includes_tax BOOLEAN NOT NULL,
    -- 整張折扣（元）
    order_discount BIGINT NOT NULL DEFAULT 0 CHECK (order_discount >= 0),
    -- 表頭倉庫：明細沒填倉庫時的預設值
    warehouse_id UUID,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX pur_order_list_idx ON pur_order (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE pur_order_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    item_id UUID NOT NULL,
    description TEXT,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    unit TEXT NOT NULL CHECK (unit IN ('stock', 'purchase')),
    stock_qty NUMERIC(18, 4) NOT NULL CHECK (stock_qty > 0),
    unit_price_minor BIGINT NOT NULL CHECK (unit_price_minor >= 0),
    discount_pct NUMERIC(7, 4) CHECK (discount_pct >= 0 AND discount_pct <= 100),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    -- 勞務沒有倉庫
    warehouse_id UUID,
    lot_no TEXT,
    expiry_date DATE,
    expected_date DATE,
    -- 已進貨的庫存數量（已過帳的進貨單合計，作廢時扣回）
    received_qty NUMERIC(18, 4) NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES pur_order (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX pur_order_line_doc_idx ON pur_order_line (workspace_id, doc_id, line_no);
CREATE INDEX pur_order_line_item_idx ON pur_order_line (workspace_id, item_id);

-- 進貨單（GR）
CREATE TABLE pur_receipt (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT CHECK (source_kind IS NULL OR source_kind = 'pur_order'),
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
    supplier_id UUID NOT NULL,
    price_includes_tax BOOLEAN NOT NULL,
    order_discount BIGINT NOT NULL DEFAULT 0 CHECK (order_discount >= 0),
    warehouse_id UUID,
    supplier_invoice_no TEXT CHECK (supplier_invoice_no ~ '^[A-Z]{2}[0-9]{8}$'),
    supplier_invoice_date DATE,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX pur_receipt_list_idx ON pur_receipt (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX pur_receipt_source_idx ON pur_receipt (workspace_id, source_id)
    WHERE source_id IS NOT NULL;

CREATE TABLE pur_receipt_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    -- 來源採購單明細
    source_line_id UUID,
    item_id UUID NOT NULL,
    description TEXT,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    unit TEXT NOT NULL CHECK (unit IN ('stock', 'purchase')),
    stock_qty NUMERIC(18, 4) NOT NULL CHECK (stock_qty > 0),
    unit_price_minor BIGINT NOT NULL CHECK (unit_price_minor >= 0),
    discount_pct NUMERIC(7, 4) CHECK (discount_pct >= 0 AND discount_pct <= 100),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    warehouse_id UUID,
    -- 既有批號，或新批號文字（過帳時取得或建立，並把 lot_id 填上）
    lot_id UUID,
    lot_no TEXT,
    expiry_date DATE,
    -- 過帳時寫入：該列未稅金額（分），等於 receipt 異動的 inflow_value_minor
    net_minor BIGINT,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES pur_receipt (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX pur_receipt_line_doc_idx ON pur_receipt_line (workspace_id, doc_id, line_no);
CREATE INDEX pur_receipt_line_source_idx ON pur_receipt_line (workspace_id, source_line_id)
    WHERE source_line_id IS NOT NULL;

-- 進貨退出單（PR）：一張退出單對應一張已過帳的進貨單
CREATE TABLE pur_return (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT CHECK (source_kind IS NULL OR source_kind = 'pur_receipt'),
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
    supplier_id UUID NOT NULL,
    receipt_id UUID NOT NULL,
    price_includes_tax BOOLEAN NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, receipt_id) REFERENCES pur_receipt (workspace_id, id)
);
CREATE INDEX pur_return_list_idx ON pur_return (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX pur_return_receipt_idx ON pur_return (workspace_id, receipt_id);

CREATE TABLE pur_return_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    -- 與 receipt_line_id 相同（共同欄位）
    source_line_id UUID,
    receipt_line_id UUID NOT NULL,
    item_id UUID NOT NULL,
    description TEXT,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    unit TEXT NOT NULL CHECK (unit IN ('stock', 'purchase')),
    stock_qty NUMERIC(18, 4) NOT NULL CHECK (stock_qty > 0),
    unit_price_minor BIGINT NOT NULL CHECK (unit_price_minor >= 0),
    discount_pct NUMERIC(7, 4) CHECK (discount_pct >= 0 AND discount_pct <= 100),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    warehouse_id UUID,
    lot_id UUID,
    lot_no TEXT,
    expiry_date DATE,
    -- 過帳時寫入：退出的未稅金額（分，等於 -inflow_value_minor）與這一列分到的未稅、稅額（元）；
    -- 退到全數時以「原列 − 已退」求得，累計退出恰好等於原進貨
    net_minor BIGINT,
    net_amount BIGINT,
    tax_amount BIGINT,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES pur_return (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, receipt_line_id) REFERENCES pur_receipt_line (workspace_id, id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX pur_return_line_doc_idx ON pur_return_line (workspace_id, doc_id, line_no);
CREATE INDEX pur_return_line_receipt_idx ON pur_return_line (workspace_id, receipt_line_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS pur_return_line;
DROP TABLE IF EXISTS pur_return;
DROP TABLE IF EXISTS pur_receipt_line;
DROP TABLE IF EXISTS pur_receipt;
DROP TABLE IF EXISTS pur_order_line;
DROP TABLE IF EXISTS pur_order;
-- +goose StatementEnd
