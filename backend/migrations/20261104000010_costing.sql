-- +goose Up
-- +goose StatementBegin
-- 成本結算（子專案 2 §5.6）：月加權平均成本。全公司合併、不分倉庫；第一段沒有 BOM。
-- 結算在同一個交易以 SET LOCAL erp.cost_writer = 'on' 寫入 inv_move.cost_minor（唯一可更新的欄位）、
-- cst_item_cost 與 cst_period；重新開啟時清除該月的 cost_minor 與成本表。

-- 成本月份：沒有列或 status = 'open' 都是尚未結算；開帳日所在月份之前不需要結算
CREATE TABLE cst_period (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    yyyymm TEXT NOT NULL CHECK (yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'),
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')),
    closed_at TIMESTAMPTZ,
    closed_by UUID,
    -- 結算事件 cost.period_closed 的 id；重新開啟的事件以 reverses_event_id 指回它
    close_event_id BIGINT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, yyyymm),
    CHECK ((status = 'closed') = (closed_at IS NOT NULL))
);

-- 每個月份、每項商品的成本計算結果（只有已結算的月份有列）。數量以庫存單位、金額以分表示。
-- sources：依異動種類的數量與金額 {move_kind: {qty, value}}
CREATE TABLE cst_item_cost (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    yyyymm TEXT NOT NULL,
    item_id UUID NOT NULL,
    open_qty NUMERIC(18, 4) NOT NULL,
    open_value BIGINT NOT NULL,
    in_valued_qty NUMERIC(18, 4) NOT NULL,
    in_valued_value BIGINT NOT NULL,
    in_avg_qty NUMERIC(18, 4) NOT NULL,
    in_avg_value BIGINT NOT NULL,
    sources JSONB NOT NULL,
    avg_unit_cost NUMERIC(30, 10) NOT NULL,
    out_qty NUMERIC(18, 4) NOT NULL,
    out_value BIGINT NOT NULL,
    end_qty NUMERIC(18, 4) NOT NULL,
    end_value BIGINT NOT NULL,
    PRIMARY KEY (workspace_id, yyyymm, item_id),
    FOREIGN KEY (workspace_id, yyyymm) REFERENCES cst_period (workspace_id, yyyymm)
        ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id)
);
-- 期初與暫估成本：每項商品最近一個已結算月份
CREATE INDEX cst_item_cost_item_idx ON cst_item_cost (workspace_id, item_id, yyyymm DESC);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS cst_item_cost;
DROP TABLE IF EXISTS cst_period;
-- +goose StatementEnd
