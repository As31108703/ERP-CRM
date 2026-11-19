-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 7：平台訂單報表確認匯入後的背景寫入（細部設計 §5.6「檔案匯入的兩段式流程」、
-- 計畫裁定 5、7）。預檢結果在檔案匯入框架的 imp_batch／imp_row；確認時把每張訂單的統一格式
-- 暫存在這裡，由背景工作 channels.import_commit 每批 50 張、每張一個命令寫入。
-- 兩張表是工作程序的作業紀錄（像 bg_job），由工作直接寫入；訂單本身一律經命令管線。
--
-- - channel_import_progress：一個已確認的匯入批次一列（imp_batch 確認後不會被刪除，只清掉列）。
-- - channel_import_order：批次內每張訂單一列，seq 是寫入順序，row_no 是檔案中這張訂單的第一列
--   （命令的冪等鍵 import:<batch_id>:<row_no>）。unified 含收件人個資，Task 17 清除。
CREATE TABLE channel_import_progress (
    batch_id UUID PRIMARY KEY REFERENCES imp_batch (id),
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    channel_account_id UUID NOT NULL,
    total INT NOT NULL CHECK (total >= 0),
    done INT NOT NULL DEFAULT 0 CHECK (done >= 0),
    failed INT NOT NULL DEFAULT 0 CHECK (failed >= 0),
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done')),
    uploaded_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    CHECK (done + failed <= total),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);
CREATE INDEX channel_import_progress_workspace_idx
    ON channel_import_progress (workspace_id, channel_account_id);

CREATE TABLE channel_import_order (
    batch_id UUID NOT NULL REFERENCES channel_import_progress (batch_id),
    seq INT NOT NULL CHECK (seq >= 1),
    row_no INT NOT NULL CHECK (row_no >= 1),
    external_order_id TEXT NOT NULL CHECK (char_length(external_order_id) BETWEEN 1 AND 100),
    unified JSONB NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    -- 進件結果（created／updated／unchanged／older_skipped／replayed）
    outcome TEXT,
    -- 失敗時的錯誤碼與遮蔽後的訊息
    error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (batch_id, seq),
    UNIQUE (batch_id, row_no)
);
-- 工作每次取下一批還沒處理的訂單
CREATE INDEX channel_import_order_pending_idx ON channel_import_order (batch_id, seq)
    WHERE status = 'pending';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS channel_import_order;
DROP TABLE IF EXISTS channel_import_progress;
-- +goose StatementEnd
