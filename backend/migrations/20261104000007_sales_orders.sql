-- +goose Up
-- +goose StatementBegin
-- 銷售（子專案 2 §5.8、§5.13）：報價單、訂單與訂金。報價與訂單不寫庫存異動；
-- 確認的訂單以「數量 − 已出貨」計入已承諾量（sales/committed.py）。

-- 報價單（QT）：同一報價系列（series_id）的各版以 revision 區分，舊版改為 superseded
CREATE TABLE sal_quote (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'sent', 'accepted', 'declined', 'superseded', 'voided')
    ),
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
    customer_id UUID NOT NULL,
    deal_id UUID,
    valid_until DATE,
    payment_terms TEXT NOT NULL DEFAULT 'cash' CHECK (payment_terms IN ('cash', 'monthly')),
    price_includes_tax BOOLEAN NOT NULL,
    order_discount BIGINT NOT NULL DEFAULT 0 CHECK (order_discount >= 0),
    series_id UUID NOT NULL,
    revision INT NOT NULL DEFAULT 1 CHECK (revision >= 1),
    order_id UUID,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    UNIQUE (workspace_id, series_id, revision),
    FOREIGN KEY (workspace_id, customer_id) REFERENCES crm_record (workspace_id, id),
    FOREIGN KEY (workspace_id, deal_id) REFERENCES crm_record (workspace_id, id)
);
CREATE INDEX sal_quote_list_idx ON sal_quote (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX sal_quote_deal_idx ON sal_quote (workspace_id, deal_id) WHERE deal_id IS NOT NULL;

-- 明細共同欄位：line_kind = item 時有商品；adjustment（例如平台負擔的折扣）沒有商品、金額為負
CREATE TABLE sal_quote_line (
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
    -- 明細的折扣金額（分，例如通路訂單賣家負擔的商品折扣），只從這一列扣除
    discount_minor BIGINT NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    bundle_snapshot JSONB,
    warehouse_id UUID,
    applied_rule_id UUID,
    applied_rule_label TEXT,
    rule_removed BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (workspace_id, id),
    CHECK ((line_kind = 'item') = (item_id IS NOT NULL)),
    CHECK (line_kind = 'adjustment' OR unit_price_minor >= 0),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES sal_quote (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX sal_quote_line_doc_idx ON sal_quote_line (workspace_id, doc_id, line_no);

-- 訂單（SO）：通路訂單的 customer_id 可以是空的，買方存成 buyer 快照（個資）
CREATE TABLE sal_order (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'confirmed', 'partially_shipped', 'shipped', 'closed', 'voided')
    ),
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
    warehouse_id UUID NOT NULL,
    delivery_date DATE,
    price_includes_tax BOOLEAN NOT NULL,
    payment_terms TEXT NOT NULL DEFAULT 'cash' CHECK (payment_terms IN ('cash', 'monthly')),
    order_discount BIGINT NOT NULL DEFAULT 0 CHECK (order_discount >= 0),
    channel_account_id UUID,
    channel_order_no TEXT,
    buyer JSONB,
    invoice_by TEXT NOT NULL DEFAULT 'merchant' CHECK (
        invoice_by IN ('merchant', 'platform', 'platform_periodic')
    ),
    buyer_tax_id TEXT,
    invoice_title TEXT,
    -- 載具類型只接受產品規則的確切值（手機條碼、自然人憑證、會員載具）
    carrier_type TEXT CHECK (carrier_type IN ('3J0002', 'CQ0001', 'vendor')),
    carrier_id_enc TEXT,
    npoban TEXT,
    want_paper BOOLEAN NOT NULL DEFAULT false,
    payment_status TEXT NOT NULL DEFAULT 'unpaid' CHECK (
        payment_status IN ('paid', 'cod', 'unpaid')
    ),
    paid_at TIMESTAMPTZ,
    payment_note TEXT,
    -- 確認當下可售量不足的商品 [{item_id, shortfall}]（只提示，不阻擋）
    shortages JSONB NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK ((channel_account_id IS NULL) = (channel_order_no IS NULL)),
    FOREIGN KEY (workspace_id, customer_id) REFERENCES crm_record (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);
CREATE INDEX sal_order_list_idx ON sal_order (workspace_id, doc_date DESC, seq DESC);
-- 重複匯入的判斷鍵
CREATE UNIQUE INDEX sal_order_channel_key
    ON sal_order (workspace_id, channel_account_id, channel_order_no)
    WHERE channel_account_id IS NOT NULL;
CREATE INDEX sal_order_open_idx ON sal_order (workspace_id)
    WHERE status IN ('confirmed', 'partially_shipped');

CREATE TABLE sal_order_line (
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
    -- 明細的折扣金額（分，例如通路訂單賣家負擔的商品折扣），只從這一列扣除
    discount_minor BIGINT NOT NULL DEFAULT 0 CHECK (discount_minor >= 0),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    bundle_snapshot JSONB,
    warehouse_id UUID,
    applied_rule_id UUID,
    applied_rule_label TEXT,
    rule_removed BOOLEAN NOT NULL DEFAULT false,
    shipped_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (shipped_qty >= 0),
    PRIMARY KEY (workspace_id, id),
    CHECK ((line_kind = 'item') = (item_id IS NOT NULL)),
    CHECK (line_kind = 'adjustment' OR unit_price_minor >= 0),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES sal_order (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX sal_order_line_doc_idx ON sal_order_line (workspace_id, doc_id, line_no);
CREATE INDEX sal_order_line_item_idx ON sal_order_line (workspace_id, item_id);

-- 訂金：含稅金額拆成未稅與稅額（元），對應一筆 kind = deposit 的發票請求；
-- 已扣抵的未稅與稅額由出貨（Task 11）累加
CREATE TABLE sal_deposit (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    order_id UUID NOT NULL,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    net BIGINT NOT NULL CHECK (net >= 0),
    tax BIGINT NOT NULL CHECK (tax >= 0),
    total BIGINT NOT NULL CHECK (total > 0 AND total = net + tax),
    request_id BIGINT NOT NULL REFERENCES evt_invoice_request (id),
    invoice_no TEXT,
    invoice_date DATE,
    applied_net BIGINT NOT NULL DEFAULT 0 CHECK (applied_net >= 0),
    applied_tax BIGINT NOT NULL DEFAULT 0 CHECK (applied_tax >= 0),
    status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested', 'issued', 'withdrawn')),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, order_id) REFERENCES sal_order (workspace_id, id)
);
CREATE INDEX sal_deposit_order_idx ON sal_deposit (workspace_id, order_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS sal_deposit;
DROP TABLE IF EXISTS sal_order_line;
DROP TABLE IF EXISTS sal_order;
DROP TABLE IF EXISTS sal_quote_line;
DROP TABLE IF EXISTS sal_quote;
-- +goose StatementEnd
