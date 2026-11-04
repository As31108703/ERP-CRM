-- +goose Up
-- +goose StatementBegin
-- 庫存帳（子專案 2 §5.3）：批號、只能新增的庫存異動，以及期初開帳、調撥、調整、盤點四種庫存單據。
-- 餘額 inv_balance 在 20261104000004 已建立（lot_key 為批號 id 的文字或空字串），由 inv_move 寫入時
-- 一併以 INSERT … ON CONFLICT DO UPDATE 更新；兩者一致由每日一致性檢查驗證。

-- 批號：同一商品內批號唯一（以 NFKC、去頭尾空白、casefold 後的 lot_no_key 判斷，不維護別名）
CREATE TABLE inv_lot (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    item_id UUID NOT NULL,
    lot_no TEXT NOT NULL,
    lot_no_key TEXT NOT NULL,
    expiry_date DATE,
    received_on DATE NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, item_id, lot_no_key),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id) ON DELETE CASCADE
);

-- 庫存異動（只能新增）。外鍵不設串聯：正式資料不刪除，串聯刪除也會被 trigger 擋下。
CREATE TABLE inv_move (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    item_id UUID NOT NULL,
    warehouse_id UUID NOT NULL,
    lot_id UUID,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty <> 0),
    doc_date DATE NOT NULL,
    doc_kind TEXT NOT NULL,
    doc_id UUID NOT NULL,
    doc_line_id UUID,
    move_kind TEXT NOT NULL CHECK (move_kind IN (
        'receipt', 'purchase_return', 'shipment', 'sales_return', 'store_sale', 'store_return',
        'transfer_out', 'transfer_in', 'count_gain', 'count_loss', 'adjust_in', 'adjust_out',
        'opening', 'issue', 'material_return', 'fg_receipt', 'subcontract_out', 'subcontract_in'
    )),
    -- 調整類（adjust_in、adjust_out）才有原因
    reason TEXT CHECK (reason IN ('scrap', 'sample', 'other')),
    bundle_item_id UUID,
    reverses_move_id BIGINT REFERENCES inv_move (id),
    inflow_value_minor BIGINT,
    cost_minor BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((move_kind IN ('adjust_in', 'adjust_out')) = (reason IS NOT NULL)),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX inv_move_balance_idx ON inv_move (workspace_id, item_id, warehouse_id);
CREATE INDEX inv_move_doc_idx ON inv_move (workspace_id, doc_kind, doc_id);
CREATE INDEX inv_move_warehouse_idx ON inv_move (workspace_id, warehouse_id, id);
CREATE INDEX inv_move_date_idx ON inv_move (workspace_id, doc_date);
CREATE INDEX inv_move_lot_idx ON inv_move (workspace_id, lot_id) WHERE lot_id IS NOT NULL;
-- 每筆異動最多被沖回一次（作廢重送也不會寫兩份反向異動）
CREATE UNIQUE INDEX inv_move_reverses_key ON inv_move (reverses_move_id)
    WHERE reverses_move_id IS NOT NULL;

-- 只能新增：拒絕 DELETE、TRUNCATE 與 UPDATE；唯一的例外是成本結算在交易內
-- SET LOCAL erp.cost_writer = 'on' 之後只改 cost_minor
CREATE FUNCTION inv_move_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE'
       AND current_setting('erp.cost_writer', true) = 'on'
       AND (to_jsonb(NEW) - 'cost_minor') = (to_jsonb(OLD) - 'cost_minor') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '庫存異動只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER inv_move_guard
    BEFORE UPDATE OR DELETE ON inv_move
    FOR EACH ROW EXECUTE FUNCTION inv_move_guard();

CREATE TRIGGER inv_move_no_truncate
    BEFORE TRUNCATE ON inv_move
    FOR EACH STATEMENT EXECUTE FUNCTION inv_move_guard();

-- 單據表頭的共同欄位（docs.DocHeader）：每張表各自宣告，seq 依建立順序
-- 期初開帳（OB）：單據日期一律等於開帳日
CREATE TABLE inv_opening (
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
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no)
);
CREATE INDEX inv_opening_list_idx ON inv_opening (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE inv_opening_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    item_id UUID NOT NULL,
    warehouse_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    unit_cost_minor BIGINT NOT NULL CHECK (unit_cost_minor >= 0),
    lot_no TEXT,
    expiry_date DATE,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES inv_opening (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX inv_opening_line_doc_idx ON inv_opening_line (workspace_id, doc_id, line_no);

-- 調撥（TR）
CREATE TABLE inv_transfer (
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
    from_warehouse_id UUID NOT NULL,
    to_warehouse_id UUID NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK (from_warehouse_id <> to_warehouse_id),
    FOREIGN KEY (workspace_id, from_warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, to_warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX inv_transfer_list_idx ON inv_transfer (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE inv_transfer_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    -- 批號商品可指定批號；未指定時過帳依先到期先出自動選
    lot_id UUID,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES inv_transfer (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX inv_transfer_line_doc_idx ON inv_transfer_line (workspace_id, doc_id, line_no);

-- 調整（AJ）：原因必填；報廢、樣品只能出庫；倉庫在明細（表頭倉庫是明細的預設值）
CREATE TABLE inv_adjust (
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
    -- 表頭倉庫可空：明細各自帶倉庫時不需要
    warehouse_id UUID,
    reason TEXT NOT NULL CHECK (reason IN ('scrap', 'sample', 'other')),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX inv_adjust_list_idx ON inv_adjust (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE inv_adjust_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    item_id UUID NOT NULL,
    warehouse_id UUID NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    -- 出庫：指定的批號（未指定時先到期先出）；入庫：既有批號或新批號（lot_no、expiry_date）
    lot_id UUID,
    lot_no TEXT,
    expiry_date DATE,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES inv_adjust (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX inv_adjust_line_doc_idx ON inv_adjust_line (workspace_id, doc_id, line_no);

-- 盤點（CT）：建立時快照該倉（與分類）每項商品、每個批號的帳面數量；
-- snapshot_move_id 是快照當下公司最後一筆異動的 id，用來算「快照之後的異動張數」
CREATE TABLE inv_count (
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
    category TEXT,
    snapshot_move_id BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX inv_count_list_idx ON inv_count (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE inv_count_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    item_id UUID NOT NULL,
    lot_id UUID,
    snapshot_qty NUMERIC(18, 4) NOT NULL,
    -- NULL 表示未盤，不產生差異
    counted_qty NUMERIC(18, 4) CHECK (counted_qty >= 0),
    PRIMARY KEY (workspace_id, id),
    UNIQUE NULLS NOT DISTINCT (workspace_id, doc_id, item_id, lot_id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES inv_count (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX inv_count_line_doc_idx ON inv_count_line (workspace_id, doc_id, line_no);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS inv_count_line;
DROP TABLE IF EXISTS inv_count;
DROP TABLE IF EXISTS inv_adjust_line;
DROP TABLE IF EXISTS inv_adjust;
DROP TABLE IF EXISTS inv_transfer_line;
DROP TABLE IF EXISTS inv_transfer;
DROP TABLE IF EXISTS inv_opening_line;
DROP TABLE IF EXISTS inv_opening;
DROP TRIGGER IF EXISTS inv_move_no_truncate ON inv_move;
DROP TRIGGER IF EXISTS inv_move_guard ON inv_move;
DROP TABLE IF EXISTS inv_move;
DROP FUNCTION IF EXISTS inv_move_guard();
DROP TABLE IF EXISTS inv_lot;
-- +goose StatementEnd
