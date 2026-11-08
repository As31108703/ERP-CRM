-- +goose Up
-- +goose StatementBegin
-- 成本結算加入製造（子專案 2 §5.6、§5.10）：每月每張工單的成本（在製品明細帳的來源），以及
-- 成本月份的人工、製造費用與分攤基礎。只有結算會寫入；重新開啟時刪除該月的列並清空這三欄。

ALTER TABLE cst_period
    ADD COLUMN labor_minor BIGINT CHECK (labor_minor >= 0),
    ADD COLUMN overhead_minor BIGINT CHECK (overhead_minor >= 0),
    ADD COLUMN allocation_basis TEXT CHECK (allocation_basis IN ('hours', 'material'));

-- 每個已結算月份、每張有成本的工單：期初（上月期末）、本月投入、轉出到完工入庫、生產損失、期末。
-- 四欄（材料、人工、製造費用、委外加工）金額都是分；期末 = 期初 + 投入 − 轉出 − 損失。
CREATE TABLE cst_wo_cost (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    yyyymm TEXT NOT NULL,
    work_order_id UUID NOT NULL,
    open_material BIGINT NOT NULL,
    open_labor BIGINT NOT NULL,
    open_overhead BIGINT NOT NULL,
    open_subcontract BIGINT NOT NULL,
    in_material BIGINT NOT NULL,
    in_labor BIGINT NOT NULL,
    in_overhead BIGINT NOT NULL,
    in_subcontract BIGINT NOT NULL,
    out_material BIGINT NOT NULL,
    out_labor BIGINT NOT NULL,
    out_overhead BIGINT NOT NULL,
    out_subcontract BIGINT NOT NULL,
    loss_minor BIGINT NOT NULL,
    end_material BIGINT NOT NULL CHECK (end_material >= 0),
    end_labor BIGINT NOT NULL CHECK (end_labor >= 0),
    end_overhead BIGINT NOT NULL CHECK (end_overhead >= 0),
    end_subcontract BIGINT NOT NULL CHECK (end_subcontract >= 0),
    -- 本月完工入庫數量與工時合計（已過帳、未作廢）
    fg_qty NUMERIC(18, 4) NOT NULL,
    hours NUMERIC(12, 2) NOT NULL,
    PRIMARY KEY (workspace_id, yyyymm, work_order_id),
    FOREIGN KEY (workspace_id, yyyymm) REFERENCES cst_period (workspace_id, yyyymm)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, work_order_id) REFERENCES mfg_work_order (workspace_id, id)
);
-- 期初：每張工單最近一個已結算月份
CREATE INDEX cst_wo_cost_wo_idx ON cst_wo_cost (workspace_id, work_order_id, yyyymm DESC);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS cst_wo_cost;
ALTER TABLE cst_period
    DROP COLUMN IF EXISTS allocation_basis,
    DROP COLUMN IF EXISTS overhead_minor,
    DROP COLUMN IF EXISTS labor_minor;
-- +goose StatementEnd
