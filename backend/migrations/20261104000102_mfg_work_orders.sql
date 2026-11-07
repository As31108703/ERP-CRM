-- +goose Up
-- +goose StatementBegin
-- 正式版製造（子專案 2 §5.9）：工單（WO）、工單用料、領料單（MI）與退料單（MR）。
-- 工單本身不寫庫存異動；用料的已領、已退、已發料累計只在領料、退料（之後的完工入庫、委外發料）
-- 過帳與作廢的同一交易中更新。供應商 supplier_id 指向 crm_record（collection = 'suppliers'），
-- 與採購單相同不設外鍵。

CREATE TABLE mfg_work_order (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('draft', 'released', 'in_progress', 'completed', 'closed', 'voided')
    ),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT CHECK (source_kind IN ('manual', 'mfg_mrp_run', 'sal_order')),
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
    item_id UUID NOT NULL,
    -- 建立時複製用料的 BOM 版本（直接填用料時可空）；之後 BOM 改版不影響已開的工單
    bom_id UUID,
    planned_qty NUMERIC(18, 4) NOT NULL CHECK (planned_qty > 0),
    completed_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (completed_qty >= 0),
    planned_start DATE,
    planned_end DATE,
    issue_warehouse_id UUID NOT NULL,
    fg_warehouse_id UUID NOT NULL,
    subcontract BOOLEAN NOT NULL DEFAULT FALSE,
    supplier_id UUID,
    -- 委外加工的未稅單價（分）
    subcontract_unit_price_minor BIGINT CHECK (subcontract_unit_price_minor >= 0),
    completed_on DATE,
    closed_on DATE,
    complete_reason TEXT,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK (planned_end IS NULL OR planned_start IS NULL OR planned_end >= planned_start),
    CHECK (NOT subcontract OR supplier_id IS NOT NULL),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, bom_id) REFERENCES mfg_bom (workspace_id, id),
    FOREIGN KEY (workspace_id, issue_warehouse_id) REFERENCES inv_warehouse (workspace_id, id),
    FOREIGN KEY (workspace_id, fg_warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX mfg_work_order_list_idx ON mfg_work_order (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX mfg_work_order_item_idx ON mfg_work_order (workspace_id, item_id, status);

-- 工單用料：建立時的快照；required_qty = need(planned_qty, line_qty, base_qty, scrap_pct)
CREATE TABLE mfg_wo_material (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    work_order_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    item_id UUID NOT NULL,
    line_qty NUMERIC(18, 4) NOT NULL CHECK (line_qty > 0),
    base_qty NUMERIC(18, 4) NOT NULL CHECK (base_qty > 0),
    scrap_pct NUMERIC(5, 2) NOT NULL DEFAULT 0 CHECK (scrap_pct >= 0 AND scrap_pct < 100),
    backflush BOOLEAN NOT NULL DEFAULT TRUE,
    required_qty NUMERIC(18, 4) NOT NULL CHECK (required_qty >= 0),
    issued_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (issued_qty >= 0),
    returned_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (returned_qty >= 0),
    -- 委外工單發料到協力廠的累計（委外加工，Task 7）
    sent_qty NUMERIC(18, 4) NOT NULL DEFAULT 0 CHECK (sent_qty >= 0),
    notes TEXT,
    PRIMARY KEY (workspace_id, id),
    CHECK (returned_qty <= issued_qty),
    FOREIGN KEY (workspace_id, work_order_id) REFERENCES mfg_work_order (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id)
);
CREATE INDEX mfg_wo_material_wo_idx ON mfg_wo_material (workspace_id, work_order_id, line_no);

-- 領料單（MI）：從倉庫領出材料給工單，明細對應工單的一項用料
CREATE TABLE mfg_issue (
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
    warehouse_id UUID NOT NULL,
    over_issue_reason TEXT,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, work_order_id) REFERENCES mfg_work_order (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX mfg_issue_list_idx ON mfg_issue (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX mfg_issue_wo_idx ON mfg_issue (workspace_id, work_order_id);

CREATE TABLE mfg_issue_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    wo_material_id UUID NOT NULL,
    item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    -- 指定的批號；未指定時過帳依先到期先出
    lot_id UUID,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES mfg_issue (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, wo_material_id) REFERENCES mfg_wo_material (workspace_id, id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX mfg_issue_line_doc_idx ON mfg_issue_line (workspace_id, doc_id, line_no);

-- 退料單（MR）：把領了沒用完的材料退回倉庫
CREATE TABLE mfg_material_return (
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
    warehouse_id UUID NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    FOREIGN KEY (workspace_id, work_order_id) REFERENCES mfg_work_order (workspace_id, id),
    FOREIGN KEY (workspace_id, warehouse_id) REFERENCES inv_warehouse (workspace_id, id)
);
CREATE INDEX mfg_material_return_list_idx
    ON mfg_material_return (workspace_id, doc_date DESC, seq DESC);
CREATE INDEX mfg_material_return_wo_idx ON mfg_material_return (workspace_id, work_order_id);

CREATE TABLE mfg_material_return_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    wo_material_id UUID NOT NULL,
    item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    -- 批號文字（草稿）；過帳時取得或建立批號並寫入 lot_id
    lot_no TEXT,
    lot_id UUID,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES mfg_material_return (workspace_id, id)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, wo_material_id) REFERENCES mfg_wo_material (workspace_id, id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    FOREIGN KEY (workspace_id, lot_id) REFERENCES inv_lot (workspace_id, id)
);
CREATE INDEX mfg_material_return_line_doc_idx
    ON mfg_material_return_line (workspace_id, doc_id, line_no);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS mfg_material_return_line;
DROP TABLE IF EXISTS mfg_material_return;
DROP TABLE IF EXISTS mfg_issue_line;
DROP TABLE IF EXISTS mfg_issue;
DROP TABLE IF EXISTS mfg_wo_material;
DROP TABLE IF EXISTS mfg_work_order;
-- +goose StatementEnd
