-- +goose Up
-- +goose StatementBegin
-- 正式版製造（子專案 2 §5.9）：BOM 表頭與明細。BOM 不是單據（沒有單號），以主件與版本號識別；
-- 同一主件同時最多一個使用中（active）的版本。

CREATE TABLE mfg_bom (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    item_id UUID NOT NULL,
    version INT NOT NULL CHECK (version >= 1),
    base_qty NUMERIC(18, 4) NOT NULL CHECK (base_qty > 0),
    status TEXT NOT NULL CHECK (status IN ('draft', 'active', 'inactive')),
    notes TEXT,
    activated_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, item_id, version),
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id)
);
CREATE UNIQUE INDEX mfg_bom_active_key ON mfg_bom (workspace_id, item_id)
    WHERE status = 'active';
CREATE INDEX mfg_bom_seq_idx ON mfg_bom (workspace_id, seq);

CREATE TABLE mfg_bom_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    bom_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    component_item_id UUID NOT NULL,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    -- 損耗率（%）：0 <= x < 100
    scrap_pct NUMERIC(5, 2) NOT NULL DEFAULT 0 CHECK (scrap_pct >= 0 AND scrap_pct < 100),
    -- 完工入庫時倒扣（沒有手動領足的部分）
    backflush BOOLEAN NOT NULL DEFAULT TRUE,
    notes TEXT,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, bom_id, component_item_id),
    FOREIGN KEY (workspace_id, bom_id) REFERENCES mfg_bom (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, component_item_id) REFERENCES inv_item (workspace_id, id)
);
CREATE INDEX mfg_bom_line_bom_idx ON mfg_bom_line (workspace_id, bom_id, line_no);

-- 第一段期間建立的正式版製造公司補上 manufacturing 模組（權威鍵是公司自己的產業；
-- 模擬工作區沒有統一編號，不受影響）
UPDATE workspace SET modules = array_append(modules, 'manufacturing')
    WHERE tax_id IS NOT NULL AND industry = 'manufacturing'
    AND NOT ('manufacturing' = ANY (modules));
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
UPDATE workspace SET modules = array_remove(modules, 'manufacturing') WHERE tax_id IS NOT NULL;
DROP TABLE IF EXISTS mfg_bom_line;
DROP TABLE IF EXISTS mfg_bom;
-- +goose StatementEnd
