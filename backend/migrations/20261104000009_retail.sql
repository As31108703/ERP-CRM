-- +goose Up
-- +goose StatementBegin
-- 零售（子專案 2 §5.12）：會員、價格規則、門市銷售單（由收銀機檔案匯入，直接過帳）、
-- 門市銷售的發票彙總與防重複匯入的鍵。另在匯入框架的批次加上種類的結構化結果。

-- 會員：會員編號以商品編號的規則正規化（NFKC、去頭尾空白、casefold）後公司內唯一；
-- 手機只留數字（phone_key），非空時公司內唯一。姓名、手機、Email、生日是個資
CREATE TABLE rtl_member (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    member_no TEXT NOT NULL,
    member_no_key TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT,
    phone_key TEXT,
    email TEXT,
    birthday DATE,
    joined_on DATE NOT NULL,
    notes TEXT,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, member_no_key),
    CHECK (phone_key IS NULL OR phone_key <> '')
);
CREATE UNIQUE INDEX rtl_member_phone_key ON rtl_member (workspace_id, phone_key)
    WHERE phone_key IS NOT NULL;
CREATE INDEX rtl_member_list_idx ON rtl_member (workspace_id, seq);

-- 價格規則：特價（固定單價，只能指定商品）或數量折扣（買滿 min_qty 減 discount_pct%，
-- 可指定商品或分類）。期間為空表示不限
CREATE TABLE rtl_price_rule (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('special_price', 'qty_discount')),
    label TEXT NOT NULL,
    item_id UUID,
    category TEXT,
    price_minor BIGINT CHECK (price_minor >= 0),
    price_includes_tax BOOLEAN,
    min_qty NUMERIC(18, 4) CHECK (min_qty > 0),
    discount_pct NUMERIC(5, 2) CHECK (discount_pct > 0 AND discount_pct < 100),
    starts_on DATE,
    ends_on DATE,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    CHECK (starts_on IS NULL OR ends_on IS NULL OR starts_on <= ends_on),
    CHECK ((item_id IS NULL) <> (category IS NULL)),
    CHECK (
        (kind = 'special_price' AND item_id IS NOT NULL AND price_minor IS NOT NULL
            AND price_includes_tax IS NOT NULL AND min_qty IS NULL AND discount_pct IS NULL)
        OR (kind = 'qty_discount' AND min_qty IS NOT NULL AND discount_pct IS NOT NULL
            AND price_minor IS NULL AND price_includes_tax IS NULL)
    )
);
CREATE INDEX rtl_price_rule_list_idx ON rtl_price_rule (workspace_id, seq);

-- 門市銷售單（RS）：一個門市倉、一個營業日（doc_date）一張；匯入確認即建立並過帳。
-- payments 是付款方式小計（元，{cash, card, other}）
CREATE TABLE rtl_store_sale (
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
    warehouse_id UUID NOT NULL,
    batch_id UUID,
    invoices_registered BOOLEAN NOT NULL DEFAULT false,
    registered_invoice_nos JSONB NOT NULL DEFAULT '[]',
    skipped_invoice_nos JSONB NOT NULL DEFAULT '[]',
    payments JSONB NOT NULL DEFAULT '{}',
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX rtl_store_sale_list_idx ON rtl_store_sale (workspace_id, doc_date DESC, seq DESC);

-- 明細：qty 負數為退貨；amount 是含稅元（檔案的金額四捨五入到元）；member_id 是以會員編號或
-- 手機找到的會員；bundle_snapshot 是組合商品的組成快照
CREATE TABLE rtl_store_sale_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    row_no INT,
    item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty <> 0),
    amount BIGINT NOT NULL,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    invoice_no TEXT,
    txn_no TEXT,
    member_id UUID,
    payment TEXT CHECK (payment IN ('cash', 'card', 'other')),
    bundle_snapshot JSONB,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES rtl_store_sale (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, member_id) REFERENCES rtl_member (workspace_id, id)
);
CREATE INDEX rtl_store_sale_line_doc_idx ON rtl_store_sale_line (workspace_id, doc_id, line_no);
CREATE INDEX rtl_store_sale_line_member_idx ON rtl_store_sale_line (workspace_id, member_id)
    WHERE member_id IS NOT NULL;

-- 門市銷售單的發票：同一張發票的多列合併為一筆（total 為含稅元合計）
CREATE TABLE rtl_store_sale_invoice (
    workspace_id UUID NOT NULL,
    store_sale_id UUID NOT NULL,
    invoice_no TEXT NOT NULL,
    invoice_date DATE NOT NULL,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('taxable', 'zero_rated', 'exempt')),
    total BIGINT NOT NULL,
    buyer_tax_id TEXT,
    voided BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (workspace_id, store_sale_id, invoice_no),
    FOREIGN KEY (workspace_id, store_sale_id) REFERENCES rtl_store_sale (workspace_id, id)
        ON DELETE CASCADE
);

-- 防重複匯入的鍵：invoice（發票號碼）、txn（門市:日期:交易序號）、file（檔案 sha256:營業日）。
-- 作廢門市銷售單時刪除它的鍵，同一批資料可以重新匯入
CREATE TABLE rtl_store_sale_key (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    key_kind TEXT NOT NULL CHECK (key_kind IN ('invoice', 'txn', 'file')),
    key TEXT NOT NULL,
    store_sale_id UUID NOT NULL,
    PRIMARY KEY (company_id, key_kind, key),
    FOREIGN KEY (company_id, store_sale_id) REFERENCES rtl_store_sale (workspace_id, id)
        ON DELETE CASCADE
);
CREATE INDEX rtl_store_sale_key_sale_idx ON rtl_store_sale_key (company_id, store_sale_id);

-- 匯入框架（platform/fileimport）的欄位，借這支 migration 加上（不是零售的資料表）：
-- 確認後種類的結構化結果（CommitResult.data，例如門市銷售的單據 id 與負庫存商品）
ALTER TABLE imp_batch ADD COLUMN result JSONB;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE imp_batch DROP COLUMN IF EXISTS result;
DROP TABLE IF EXISTS rtl_store_sale_key;
DROP TABLE IF EXISTS rtl_store_sale_invoice;
DROP TABLE IF EXISTS rtl_store_sale_line;
DROP TABLE IF EXISTS rtl_store_sale;
DROP TABLE IF EXISTS rtl_price_rule;
DROP TABLE IF EXISTS rtl_member;
-- +goose StatementEnd
