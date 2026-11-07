-- +goose Up
-- +goose StatementBegin
-- 正式版製造（子專案 2 §5.9）：物料需求規劃（MRP）的計算結果。每次計算寫一筆 run 與各建議列；
-- 只有同一家公司最新一次計算可以轉單，轉出的單據記在建議列上（一列只能轉一次）。

CREATE TABLE mfg_mrp_run (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    run_at TIMESTAMPTZ NOT NULL,
    run_by UUID,
    -- 計算當時公司最後一個事件的 seq
    as_of_event_seq BIGINT NOT NULL CHECK (as_of_event_seq >= 0),
    -- 計算依據的指紋：事件 seq、採購單／訂單／工單／BOM 的筆數與 row_version 合計、商品計算
    -- 欄位的雜湊（確認採購單、下達工單、改商品主檔都不寫事件）；轉單成功後更新
    as_of_fingerprint TEXT NOT NULL,
    today DATE NOT NULL,
    seq BIGSERIAL NOT NULL,
    PRIMARY KEY (workspace_id, id)
);
CREATE INDEX mfg_mrp_run_seq_idx ON mfg_mrp_run (workspace_id, seq);

CREATE TABLE mfg_mrp_line (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    run_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('buy', 'make', 'subcontract')),
    item_id UUID NOT NULL,
    supplier_id UUID,
    qty NUMERIC(18, 4) NOT NULL CHECK (qty > 0),
    due_date DATE NOT NULL,
    release_date DATE NOT NULL,
    late BOOLEAN NOT NULL DEFAULT FALSE,
    reason TEXT NOT NULL,
    -- 還沒下達或確認、所以不計入供給的草稿：[{kind, doc_no}]
    drafts JSONB NOT NULL DEFAULT '[]'::jsonb,
    converted_kind TEXT CHECK (converted_kind IN ('pur_order', 'mfg_work_order')),
    converted_id UUID,
    converted_doc_no TEXT,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, run_id, line_no),
    CHECK ((converted_kind IS NULL) = (converted_id IS NULL)),
    FOREIGN KEY (workspace_id, run_id) REFERENCES mfg_mrp_run (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, item_id) REFERENCES inv_item (workspace_id, id),
    -- 供應商是往來對象（crm_record，collection = 'suppliers'）
    FOREIGN KEY (workspace_id, supplier_id) REFERENCES crm_record (workspace_id, id)
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS mfg_mrp_line;
DROP TABLE IF EXISTS mfg_mrp_run;
-- +goose StatementEnd
