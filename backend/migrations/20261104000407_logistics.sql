-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 11：物流帳號、託運單與貨態紀錄（細部設計 §5.5「物流」、§5.10）。
-- 外鍵一律帶公司（裁定 R-14）：別家公司的通路訂單、銷售訂單、出貨單與物流帳號接不上來。
--
-- - logistics_account：一家公司的一個物流服務帳號（例如「綠界（特店 3002607）」「新竹物流（客代
--   xxxx）」）。route_token 是貨態通知網址裡的隨機路由碼（不是公司 id），全系統唯一。
--   merchant_ref 是特店編號或客代（不是機密）；機密放在憑證保管庫（ref = 物流帳號 id）。
-- - consignment：一張託運單或超商寄件單。provider_ref（綠界 AllPayLogisticsID 等）在同一家公司、
--   同一個物流服務內唯一；(carrier, tracking_number) 在沒有作廢的託運單中唯一（同一個託運單號
--   不能用在兩張訂單）。金額是新臺幣整數元。
-- - consignment_event：只能新增的貨態紀錄。(consignment_id, provider_status_code, occurred_at)
--   唯一，重複的通知自然去重；trigger 拒絕 UPDATE、DELETE、TRUNCATE。
CREATE TABLE logistics_account (
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    id UUID NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('ecpay', 'tcat', 'hct', 'platform', 'manual')),
    display_name TEXT NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 100),
    merchant_ref TEXT CHECK (char_length(merchant_ref) BETWEEN 1 AND 100),
    environment TEXT NOT NULL DEFAULT 'live' CHECK (environment IN ('test', 'live')),
    connection TEXT NOT NULL DEFAULT 'file' CHECK (connection IN ('api', 'file')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
    route_token CHAR(32) NOT NULL UNIQUE,
    services TEXT[] NOT NULL DEFAULT '{}'
        CHECK (services <@ ARRAY['home', 'cvs_c2c', 'cvs_b2c']::TEXT[]),
    b2c_verified BOOLEAN NOT NULL DEFAULT false,
    sender JSONB NOT NULL DEFAULT '{}'::jsonb,
    seq BIGSERIAL,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id)
);

CREATE TABLE consignment (
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    id UUID NOT NULL,
    channel_order_id UUID,
    sales_order_id UUID,
    shipment_id UUID,
    logistics_account_id UUID,
    provider TEXT NOT NULL CHECK (provider IN ('ecpay', 'tcat', 'hct', 'platform', 'manual')),
    carrier TEXT NOT NULL CHECK (char_length(carrier) BETWEEN 1 AND 40),
    service TEXT NOT NULL CHECK (service IN ('home', 'cvs_c2c', 'cvs_b2c')),
    provider_ref TEXT CHECK (char_length(provider_ref) BETWEEN 1 AND 100),
    merchant_trade_no TEXT CHECK (char_length(merchant_trade_no) BETWEEN 1 AND 40),
    tracking_number TEXT CHECK (char_length(tracking_number) BETWEEN 1 AND 50),
    cvs_payment_no TEXT CHECK (char_length(cvs_payment_no) BETWEEN 1 AND 50),
    cvs_store JSONB,
    cod_amount INT CHECK (cod_amount >= 0),
    status TEXT NOT NULL CHECK (
        status IN (
            'requested', 'created', 'in_transit', 'arrived_store', 'delivered', 'returning',
            'returned', 'failed', 'void'
        )
    ),
    needs_query BOOLEAN NOT NULL DEFAULT false,
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    label_printed_at TIMESTAMPTZ,
    last_polled_at TIMESTAMPTZ,
    closed_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id),
    CHECK (channel_order_id IS NOT NULL OR sales_order_id IS NOT NULL),
    FOREIGN KEY (workspace_id, channel_order_id) REFERENCES channel_order (workspace_id, id),
    FOREIGN KEY (workspace_id, sales_order_id) REFERENCES sal_order (workspace_id, id),
    FOREIGN KEY (workspace_id, shipment_id) REFERENCES sal_shipment (workspace_id, id),
    FOREIGN KEY (workspace_id, logistics_account_id)
        REFERENCES logistics_account (workspace_id, id)
);
CREATE UNIQUE INDEX consignment_provider_ref_key
    ON consignment (workspace_id, provider, provider_ref) WHERE provider_ref IS NOT NULL;
CREATE UNIQUE INDEX consignment_tracking_key
    ON consignment (workspace_id, carrier, tracking_number)
    WHERE tracking_number IS NOT NULL AND status <> 'void';
CREATE INDEX consignment_channel_order_idx
    ON consignment (workspace_id, channel_order_id) WHERE channel_order_id IS NOT NULL;
CREATE INDEX consignment_sales_order_idx
    ON consignment (workspace_id, sales_order_id) WHERE sales_order_id IS NOT NULL;
CREATE INDEX consignment_list_idx ON consignment (workspace_id, created_at DESC, id DESC);
-- 未結案的託運單（貨態補漏）
CREATE INDEX consignment_open_idx ON consignment (workspace_id) WHERE closed_at IS NULL;

CREATE TABLE consignment_event (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL,
    consignment_id UUID NOT NULL,
    provider_status_code TEXT NOT NULL CHECK (char_length(provider_status_code) BETWEEN 1 AND 40),
    status TEXT CHECK (
        status IN (
            'requested', 'created', 'in_transit', 'arrived_store', 'delivered', 'returning',
            'returned', 'failed', 'void'
        )
    ),
    occurred_at TIMESTAMPTZ NOT NULL,
    message TEXT CHECK (char_length(message) <= 200),
    source TEXT NOT NULL CHECK (source IN ('push', 'poll', 'file', 'manual', 'platform')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (consignment_id, provider_status_code, occurred_at),
    FOREIGN KEY (workspace_id, consignment_id) REFERENCES consignment (workspace_id, id)
);
CREATE INDEX consignment_event_consignment_idx
    ON consignment_event (workspace_id, consignment_id, occurred_at);

CREATE FUNCTION consignment_event_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '貨態紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER consignment_event_guard
    BEFORE UPDATE OR DELETE ON consignment_event
    FOR EACH ROW EXECUTE FUNCTION consignment_event_guard();
-- 測試清空資料時以 session_replication_role = replica 略過 trigger
CREATE TRIGGER consignment_event_no_truncate
    BEFORE TRUNCATE ON consignment_event
    FOR EACH STATEMENT EXECUTE FUNCTION consignment_event_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS consignment_event;
DROP FUNCTION IF EXISTS consignment_event_guard();
DROP TABLE IF EXISTS consignment;
DROP TABLE IF EXISTS logistics_account;
-- +goose StatementEnd