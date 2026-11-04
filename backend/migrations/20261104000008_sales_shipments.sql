-- +goose Up
-- +goose StatementBegin
-- 出貨與銷貨退回（子專案 2 §5.8、§5.11、§5.12）：出貨單寫 shipment 異動、會計事件與 sale 發票請求，
-- 依序扣抵已開立的訂金；銷貨退回單寫 sales_return（報廢另寫 adjust_out）、會計事件，
-- 原出貨已有發票時寫 adjustment 發票請求。

-- 出貨單（SH）：由訂單轉出（order_id）或直接開；金額在過帳時存在明細上
CREATE TABLE sal_shipment (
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
    customer_id UUID,
    order_id UUID,
    warehouse_id UUID NOT NULL,
    price_includes_tax BOOLEAN NOT NULL,
    payment_terms TEXT NOT NULL DEFAULT 'cash' CHECK (payment_terms IN ('cash', 'monthly')),
    invoice_by TEXT NOT NULL DEFAULT 'merchant' CHECK (
        invoice_by IN ('merchant', 'platform', 'platform_periodic')
    ),
    carrier TEXT,
    tracking_no TEXT,
    -- 子專案 4 回填的發票號碼（回呼 sales.invoice_issued）；有號碼後不能作廢
    invoice_no TEXT,
    invoice_date DATE,
    invoice_voided_at TIMESTAMPTZ,
    -- 扣抵的訂金合計（元），明細在 sal_shipment_deposit
    deposit_net_applied BIGINT NOT NULL DEFAULT 0,
    deposit_tax_applied BIGINT NOT NULL DEFAULT 0,
    sale_request_id BIGINT REFERENCES evt_invoice_request (id),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, customer_id) REFERENCES crm_record (workspace_id, id),
    FOREIGN KEY (workspace_id, order_id) REFERENCES sal_order (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX sal_shipment_list_idx ON sal_shipment (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX sal_shipment_order_idx ON sal_shipment (workspace_id, order_id)
    WHERE order_id IS NOT NULL;
CREATE INDEX sal_shipment_request_idx ON sal_shipment (sale_request_id)
    WHERE sale_request_id IS NOT NULL;

-- 明細：source_line_id 指向訂單明細；調整列（平台折扣）沒有商品、金額為負；
-- lot_id／lot_no 是指定的批號（沒填時過帳依先到期先出）；金額欄位在過帳時寫入
CREATE TABLE sal_shipment_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    line_kind TEXT NOT NULL CHECK (line_kind IN ('item', 'adjustment')),
    item_id UUID,
    description TEXT,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    unit_price_minor BIGINT NOT NULL,
    discount_pct NUMERIC(7, 4) CHECK (discount_pct >= 0 AND discount_pct <= 100),
    discount_minor BIGINT NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    bundle_snapshot JSONB,
    warehouse_id UUID,
    lot_id UUID,
    lot_no TEXT,
    amount_minor BIGINT,
    net_minor BIGINT,
    net_amount BIGINT,
    tax_amount BIGINT,
    PRIMARY KEY (workspace_id, id),
    CHECK ((line_kind = 'item') = (item_id IS NOT NULL)),
    CHECK (line_kind = 'adjustment' OR unit_price_minor >= 0),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES sal_shipment (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX sal_shipment_line_doc_idx ON sal_shipment_line (workspace_id, doc_id, line_no);
CREATE INDEX sal_shipment_line_source_idx ON sal_shipment_line (workspace_id, source_line_id)
    WHERE source_line_id IS NOT NULL;

-- 出貨扣抵的訂金（元）；出貨單作廢時 reversed = true，並扣回訂金的已扣抵金額
CREATE TABLE sal_shipment_deposit (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    shipment_id UUID NOT NULL,
    deposit_id UUID NOT NULL,
    request_id BIGINT NOT NULL REFERENCES evt_invoice_request (id),
    net BIGINT NOT NULL CHECK (net >= 0),
    tax BIGINT NOT NULL CHECK (tax >= 0),
    reversed BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, shipment_id, deposit_id),
    FOREIGN KEY (workspace_id, shipment_id) REFERENCES sal_shipment (workspace_id, id),
    FOREIGN KEY (workspace_id, deposit_id) REFERENCES sal_deposit (workspace_id, id)
);

-- 銷貨退回單（SR）：一張對應一張已過帳的出貨單
CREATE TABLE sal_return (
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
    shipment_id UUID NOT NULL,
    disposition TEXT NOT NULL DEFAULT 'restock' CHECK (disposition IN ('restock', 'scrap')),
    -- 原出貨已有發票時的 adjustment 請求與子專案 4 回填的結果（回呼 sales.invoice_adjusted）
    adjustment_request_id BIGINT REFERENCES evt_invoice_request (id),
    adjustment_result TEXT CHECK (adjustment_result IN ('voided', 'allowance')),
    adjustment_no TEXT,
    adjustment_date DATE,
    -- 退回按比例沖回的訂金扣抵 [{request_id, net, tax}]（元，正數；過帳時寫入）
    deposit_applied JSONB NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, shipment_id) REFERENCES sal_shipment (workspace_id, id)
);
CREATE INDEX sal_return_list_idx ON sal_return (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX sal_return_shipment_idx ON sal_return (workspace_id, shipment_id);
CREATE INDEX sal_return_request_idx ON sal_return (adjustment_request_id)
    WHERE adjustment_request_id IS NOT NULL;

-- 明細：qty = 0 是純折讓列（allowance_minor > 0，分）；調整列（line_kind = adjustment）沒有商品，
-- 按比例退回原出貨分到的平台折扣（金額為負）；金額欄位在過帳時寫入
CREATE TABLE sal_return_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    shipment_line_id UUID NOT NULL,
    line_kind TEXT NOT NULL DEFAULT 'item' CHECK (line_kind IN ('item', 'adjustment')),
    item_id UUID,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty >= 0),
    allowance_minor BIGINT NOT NULL DEFAULT 0 CHECK (allowance_minor >= 0),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    warehouse_id UUID,
    lot_id UUID,
    amount_minor BIGINT,
    net_minor BIGINT,
    net_amount BIGINT,
    tax_amount BIGINT,
    allowance_net BIGINT,
    allowance_tax BIGINT,
    PRIMARY KEY (workspace_id, id),
    CHECK ((line_kind = 'item') = (item_id IS NOT NULL)),
    CHECK (line_kind = 'adjustment' OR qty > 0 OR allowance_minor > 0),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES sal_return (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, shipment_line_id) REFERENCES sal_shipment_line (workspace_id, id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX sal_return_line_doc_idx ON sal_return_line (workspace_id, doc_id, line_no);
CREATE INDEX sal_return_line_source_idx ON sal_return_line (workspace_id, shipment_line_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS sal_return_line;
DROP TABLE IF EXISTS sal_return;
DROP TABLE IF EXISTS sal_shipment_deposit;
DROP TABLE IF EXISTS sal_shipment_line;
DROP TABLE IF EXISTS sal_shipment;
-- +goose StatementEnd
