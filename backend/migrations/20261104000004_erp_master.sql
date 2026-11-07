-- +goose Up
-- +goose StatementBegin
-- 正式版主檔（子專案 2 §5.3）：商品與組合商品、倉庫、庫存餘額（本 migration 只建表）、
-- 客戶與供應商共用的交易資料與銀行帳戶、通路帳號。
-- 唯一性一律以正規化後的鍵（code_key、barcode、帳號只留數字）判斷，不維護任何別名表。

-- 供應商沿用 crm 的通用紀錄，新增正式模式集合 suppliers（模擬模式不會寫入）
ALTER TABLE crm_record DROP CONSTRAINT crm_record_collection_check;
ALTER TABLE crm_record ADD CONSTRAINT crm_record_collection_check CHECK (
    collection IN ('customers', 'contacts', 'deals', 'cases', 'tasks', 'milestones', 'suppliers')
);

CREATE TABLE inv_warehouse (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    code TEXT NOT NULL,
    code_key TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('warehouse', 'store', 'subcontractor')),
    nettable BOOLEAN NOT NULL DEFAULT TRUE,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, code_key)
);

CREATE TABLE inv_item (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    code TEXT NOT NULL,
    code_key TEXT NOT NULL,
    barcode TEXT,
    name TEXT NOT NULL,
    spec TEXT,
    category TEXT,
    item_type TEXT NOT NULL CHECK (
        item_type IN ('goods', 'material', 'semi', 'finished', 'service', 'bundle')
    ),
    replenish TEXT CHECK (replenish IN ('buy', 'make', 'subcontract')),
    stock_unit TEXT NOT NULL,
    purchase_unit TEXT NOT NULL,
    purchase_factor INT NOT NULL DEFAULT 1 CHECK (purchase_factor >= 1),
    allow_fraction BOOLEAN NOT NULL DEFAULT FALSE,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    sale_price_minor BIGINT NOT NULL DEFAULT 0 CHECK (sale_price_minor >= 0),
    wholesale_price_minor BIGINT CHECK (wholesale_price_minor >= 0),
    purchase_price_minor BIGINT CHECK (purchase_price_minor >= 0),
    lot_tracked BOOLEAN NOT NULL DEFAULT FALSE,
    shelf_life_days INT CHECK (shelf_life_days >= 1),
    safety_stock NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    reorder_point NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (reorder_point >= 0),
    lead_time_days INT NOT NULL DEFAULT 0 CHECK (lead_time_days >= 0),
    min_order_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (min_order_qty >= 0),
    order_multiple NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (order_multiple >= 0),
    default_supplier_id UUID,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, code_key)
);
-- 條碼非空時公司內唯一（已正規化為只留數字）
CREATE UNIQUE INDEX inv_item_barcode_key ON inv_item (workspace_id, barcode)
    WHERE barcode IS NOT NULL;
CREATE INDEX inv_item_seq_idx ON inv_item (workspace_id, seq);

CREATE TABLE inv_bundle_line (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    bundle_item_id UUID NOT NULL,
    component_item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    seq INT NOT NULL CHECK (seq >= 1),
    PRIMARY KEY (workspace_id, bundle_item_id, component_item_id),
    FOREIGN KEY (workspace_id, bundle_item_id) REFERENCES inv_item (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, component_item_id) REFERENCES inv_item (workspace_id, id)
        ON DELETE CASCADE
);
CREATE INDEX inv_bundle_line_component_idx ON inv_bundle_line (workspace_id, component_item_id);

-- 庫存餘額：本 migration 只建表，由庫存異動（Task 7）寫入；lot_key 為批號 id 或空字串
CREATE TABLE inv_balance (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    item_id UUID NOT NULL,
    warehouse_id UUID NOT NULL,
    lot_key TEXT NOT NULL DEFAULT '',
    qty NUMERIC(18, 4) NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, warehouse_id, lot_key),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
        ON DELETE CASCADE
);
CREATE INDEX inv_balance_warehouse_idx ON inv_balance (workspace_id, warehouse_id);

-- 客戶與供應商共用的交易資料，與 crm_record 一對一（party_id 不設外鍵：crm_record 的主鍵是
-- (workspace_id, id)，由命令在同一交易建立）
CREATE TABLE party_trade_profile (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    party_id UUID NOT NULL,
    collection TEXT NOT NULL CHECK (collection IN ('customers', 'suppliers')),
    code TEXT NOT NULL,
    code_key TEXT NOT NULL,
    tax_id TEXT,
    invoice_title TEXT,
    billing_address TEXT,
    shipping_address TEXT,
    payment_terms TEXT NOT NULL DEFAULT 'cash' CHECK (payment_terms IN ('cash', 'monthly')),
    terms_days INT NOT NULL DEFAULT 0 CHECK (terms_days BETWEEN 0 AND 180),
    price_includes_tax BOOLEAN NOT NULL DEFAULT TRUE,
    default_warehouse_id UUID,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, party_id),
    UNIQUE (company_id, collection, code_key)
);
CREATE UNIQUE INDEX party_trade_profile_tax_id_key
    ON party_trade_profile (company_id, collection, tax_id) WHERE tax_id IS NOT NULL;

CREATE TABLE party_bank_account (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    party_id UUID NOT NULL,
    bank_code CHAR(3) NOT NULL,
    account_no TEXT NOT NULL,
    PRIMARY KEY (company_id, bank_code, account_no),
    FOREIGN KEY (company_id, party_id) REFERENCES party_trade_profile (company_id, party_id)
        ON DELETE CASCADE
);
CREATE INDEX party_bank_account_party_idx ON party_bank_account (company_id, party_id);

CREATE TABLE sal_channel_account (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (
        kind IN ('shopee', 'momo_supplier', 'momo_store', 'pchome_24h', 'website')
    ),
    display_name TEXT NOT NULL,
    external_shop_id TEXT,
    default_warehouse_id UUID,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (company_id, id)
);
-- 同一公司同一通路的店鋪編號唯一；同一個平台賣場不能同時掛在兩家公司（全域唯一）
CREATE UNIQUE INDEX sal_channel_account_company_shop_key
    ON sal_channel_account (company_id, kind, external_shop_id) WHERE external_shop_id IS NOT NULL;
CREATE UNIQUE INDEX sal_channel_account_shop_key
    ON sal_channel_account (kind, external_shop_id) WHERE external_shop_id IS NOT NULL;

-- backfill:begin
-- 這個 migration 之前建立的公司補上主檔（與 erp_company_setting 的補建相同，只處理 tax_id 不為
-- NULL 的公司）；程式端對應 inventory/bootstrap 與 parties.service.ensure_profile。
-- 每個 INSERT 都是 ON CONFLICT DO NOTHING，重跑不會改變結果。
INSERT INTO doc_sequence (company_id, doc_code, yyyymm, last_no)
SELECT id, 'WH', '000000', 1 FROM workspace WHERE tax_id IS NOT NULL
ON CONFLICT (company_id, doc_code, yyyymm)
DO UPDATE SET last_no = GREATEST(doc_sequence.last_no, 1);

INSERT INTO inv_warehouse (workspace_id, id, code, code_key, name, kind, nettable)
SELECT w.id, gen_random_uuid(), 'WH01', 'wh01', '總倉', 'warehouse', TRUE
FROM workspace w
WHERE w.tax_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM inv_warehouse h WHERE h.workspace_id = w.id)
ON CONFLICT (workspace_id, code_key) DO NOTHING;

INSERT INTO inv_item (workspace_id, id, code, code_key, name, item_type, stock_unit,
                      purchase_unit, tax_type, sale_price_minor)
SELECT w.id, gen_random_uuid(), 'SHIPPING', 'shipping', '運費', 'service', '式', '式',
       'taxable', 0
FROM workspace w
WHERE w.tax_id IS NOT NULL
ON CONFLICT (workspace_id, code_key) DO NOTHING;

-- 既有客戶的交易資料：編號 C000001… 依建立順序（seq）；已有交易資料的客戶不動，
-- 新編號接在該公司目前最大的客戶編號之後
INSERT INTO party_trade_profile (company_id, party_id, collection, code, code_key)
SELECT r.workspace_id, r.id, 'customers',
       'C' || lpad((COALESCE(base.n, 0) + r.rn)::text, 6, '0'),
       'c' || lpad((COALESCE(base.n, 0) + r.rn)::text, 6, '0')
FROM (
    SELECT c.workspace_id, c.id,
           row_number() OVER (PARTITION BY c.workspace_id ORDER BY c.seq) AS rn
    FROM crm_record c
    JOIN workspace w ON w.id = c.workspace_id AND w.tax_id IS NOT NULL
    WHERE c.collection = 'customers'
      AND NOT EXISTS (
          SELECT 1 FROM party_trade_profile p
          WHERE p.company_id = c.workspace_id AND p.party_id = c.id
      )
) r
LEFT JOIN (
    SELECT company_id, count(*) AS n
    FROM party_trade_profile WHERE collection = 'customers' GROUP BY company_id
) base ON base.company_id = r.workspace_id
ON CONFLICT DO NOTHING;

INSERT INTO doc_sequence (company_id, doc_code, yyyymm, last_no)
SELECT company_id, 'C', '000000', count(*)
FROM party_trade_profile WHERE collection = 'customers' GROUP BY company_id
ON CONFLICT (company_id, doc_code, yyyymm)
DO UPDATE SET last_no = GREATEST(doc_sequence.last_no, EXCLUDED.last_no);
-- backfill:end
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS sal_channel_account;
DROP TABLE IF EXISTS party_bank_account;
DROP TABLE IF EXISTS party_trade_profile;
DROP TABLE IF EXISTS inv_balance;
DROP TABLE IF EXISTS inv_bundle_line;
DROP TABLE IF EXISTS inv_item;
DROP TABLE IF EXISTS inv_warehouse;
DELETE FROM crm_record WHERE collection = 'suppliers';
ALTER TABLE crm_record DROP CONSTRAINT crm_record_collection_check;
ALTER TABLE crm_record ADD CONSTRAINT crm_record_collection_check CHECK (
    collection IN ('customers', 'contacts', 'deals', 'cases', 'tasks', 'milestones')
);
-- +goose StatementEnd
