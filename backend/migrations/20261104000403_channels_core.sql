-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 3：通路的連線設定、平台訂單與它的修訂紀錄（細部設計 §5.5）。
-- 通路帳號主檔是子專案 2 的 sal_channel_account（主鍵 (company_id, id)），這裡的外鍵一律帶公司
-- （裁定 R-14），別家公司的通路帳號、銷售訂單接不上來。
--
-- - channel_connection：通路帳號一對一的附表。沒有資料列時視為 connection = 'file'、
--   status = 'active'（讀取時補預設值，第一次寫入時才建立）。
-- - channel_order：一張平台訂單只有一列，(workspace_id, channel_account_id, external_order_id)
--   唯一是進件冪等的根本。unified 是最新採用的統一格式；money_digest 是金額與各行
--   （貨號、數量、單價、折扣）的雜湊，accepted_money_digest 是轉成銷售訂單時的值。
--   attention 是待處理的問題代碼（null 表示沒有問題）。
-- - channel_order_revision：只能新增；每次採用新資料寫一列。唯一可以改的是 unified 的 buyer 與
--   recipient（訂單結案後遮蔽個資），不能刪除。
CREATE TABLE channel_connection (
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    channel_account_id UUID NOT NULL,
    connection TEXT NOT NULL DEFAULT 'file' CHECK (connection IN ('file', 'api')),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'disconnected')),
    authorized_until TIMESTAMPTZ,
    last_synced_at TIMESTAMPTZ,
    last_import_at TIMESTAMPTZ,
    last_push_at TIMESTAMPTZ,
    backoff_until TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, channel_account_id),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);

CREATE TABLE channel_order (
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    id UUID NOT NULL,
    channel_account_id UUID NOT NULL,
    external_order_id TEXT NOT NULL CHECK (char_length(external_order_id) BETWEEN 1 AND 100),
    status TEXT NOT NULL CHECK (
        status IN (
            'pending_payment', 'awaiting_shipment', 'shipped', 'delivered', 'completed',
            'cancelled', 'return_requested', 'unknown'
        )
    ),
    status_raw TEXT,
    observed_at TIMESTAMPTZ NOT NULL,
    raw_digest TEXT NOT NULL,
    unified JSONB NOT NULL,
    money_digest TEXT NOT NULL,
    sales_order_id UUID,
    accepted_money_digest TEXT,
    attention TEXT,
    attention_params JSONB NOT NULL DEFAULT '{}'::jsonb,
    public_version INT NOT NULL DEFAULT 0 CHECK (public_version >= 0),
    pii_masked_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, channel_account_id, external_order_id),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id),
    FOREIGN KEY (workspace_id, sales_order_id) REFERENCES sal_order (workspace_id, id)
);
-- 待處理清單與計數
CREATE INDEX channel_order_attention_idx ON channel_order (workspace_id)
    WHERE attention IS NOT NULL;
CREATE INDEX channel_order_sales_order_idx ON channel_order (workspace_id, sales_order_id)
    WHERE sales_order_id IS NOT NULL;

CREATE TABLE channel_order_revision (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL,
    channel_order_id UUID NOT NULL,
    at TIMESTAMPTZ NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('file', 'api', 'push', 'open_api')),
    raw_digest TEXT NOT NULL,
    status_before TEXT,
    status_after TEXT NOT NULL,
    unified JSONB NOT NULL,
    note TEXT,
    FOREIGN KEY (workspace_id, channel_order_id) REFERENCES channel_order (workspace_id, id)
);
CREATE INDEX channel_order_revision_order_idx
    ON channel_order_revision (workspace_id, channel_order_id, id);

-- 修訂紀錄只能新增：拒絕 DELETE 與 TRUNCATE；UPDATE 只能改 unified 的 buyer、recipient（個資遮蔽）
CREATE FUNCTION channel_order_revision_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- 只允許遮蔽 unified 裡的買方與收件人；其他欄位與 unified 的其他內容（金額、明細、狀態、
        -- 來源）都不能改
        IF (to_jsonb(NEW) - 'unified') IS NOT DISTINCT FROM (to_jsonb(OLD) - 'unified')
            AND (NEW.unified - 'buyer' - 'recipient')
                IS NOT DISTINCT FROM (OLD.unified - 'buyer' - 'recipient') THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '平台訂單的修訂紀錄只能新增，只有個資遮蔽可以修改內容'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '平台訂單的修訂紀錄不能刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER channel_order_revision_guard
    BEFORE UPDATE OR DELETE ON channel_order_revision
    FOR EACH ROW EXECUTE FUNCTION channel_order_revision_guard();
-- 測試清空資料時以 session_replication_role = replica 略過 trigger
CREATE TRIGGER channel_order_revision_no_truncate
    BEFORE TRUNCATE ON channel_order_revision
    FOR EACH STATEMENT EXECUTE FUNCTION channel_order_revision_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS channel_order_revision;
DROP FUNCTION IF EXISTS channel_order_revision_guard();
DROP TABLE IF EXISTS channel_order;
DROP TABLE IF EXISTS channel_connection;
-- +goose StatementEnd
