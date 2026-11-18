-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 5：送給客戶官網的 webhook（細部設計 §5.12）。三張表都屬於公司（正式模式）或
-- 沙盒工作區（模擬模式），隨 workspace 刪除而串聯刪除。
--
-- - webhook_endpoint：官網接收通知的網址與訂閱的事件。密鑰以 `APP__SECRET_KEY` 衍生的金鑰加密，
--   並綁定 [workspace_id, id]（secretbox.encrypt_bound），密文搬到別列就解不開。輪換後舊密鑰放在
--   previous_secret_enc，到 previous_expires_at 為止仍會一起簽章。
--   consecutive_failure_since：最近一次送達之後第一次失敗的時間（送達或重新啟用時清除）。
-- - outbound_event：對外事件（`evt_` 加時間排序 id），dedup_key 在同一家公司內唯一，
--   同一件事只會發一次。payload 是事件本文的 data。
-- - webhook_delivery：一個事件送到一個端點的投遞狀態；attempt 是已嘗試的次數。
CREATE TABLE webhook_endpoint (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    url TEXT NOT NULL CHECK (char_length(url) BETWEEN 1 AND 2000),
    events TEXT[] NOT NULL CHECK (cardinality(events) >= 1),
    secret_enc TEXT NOT NULL,
    previous_secret_enc TEXT,
    previous_expires_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    disabled_reason TEXT CHECK (char_length(disabled_reason) <= 200),
    consecutive_failure_since TIMESTAMPTZ,
    created_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    PRIMARY KEY (workspace_id, id),
    CHECK ((status = 'disabled') = (disabled_reason IS NOT NULL)),
    CHECK ((previous_secret_enc IS NULL) = (previous_expires_at IS NULL))
);

CREATE TABLE outbound_event (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id TEXT PRIMARY KEY CHECK (id ~ '^evt_[0-9A-HJKMNP-TV-Z]{26}$'),
    type TEXT NOT NULL CHECK (char_length(type) BETWEEN 1 AND 50),
    payload JSONB NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    dedup_key TEXT NOT NULL CHECK (char_length(dedup_key) BETWEEN 1 AND 200),
    channel_order_ref TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (workspace_id, dedup_key),
    -- 投遞以 (workspace_id, event_id) 參照，別家公司的事件接不上來（裁定 R-14）
    UNIQUE (workspace_id, id)
);
CREATE INDEX outbound_event_workspace_idx ON outbound_event (workspace_id, created_at);

CREATE TABLE webhook_delivery (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    endpoint_id UUID NOT NULL,
    event_id TEXT NOT NULL,
    attempt INT NOT NULL DEFAULT 0 CHECK (attempt >= 0),
    -- 這一輪排程開始前已經送過的次數（手動重送開始新的一輪；first_attempt_at 是這一輪的第一次）
    round_base_attempt INT NOT NULL DEFAULT 0 CHECK (round_base_attempt BETWEEN 0 AND attempt),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'delivered', 'failed')),
    first_attempt_at TIMESTAMPTZ,
    last_attempt_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ,
    last_status_code INT,
    last_error TEXT CHECK (char_length(last_error) <= 512),
    last_response_excerpt TEXT CHECK (char_length(last_response_excerpt) <= 512),
    delivered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (endpoint_id, event_id),
    FOREIGN KEY (workspace_id, endpoint_id)
        REFERENCES webhook_endpoint (workspace_id, id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id, event_id)
        REFERENCES outbound_event (workspace_id, id) ON DELETE CASCADE,
    CHECK ((status = 'delivered') = (delivered_at IS NOT NULL))
);
-- 投遞紀錄（新到舊）與最近 24 小時的失敗次數
CREATE INDEX webhook_delivery_workspace_idx ON webhook_delivery (workspace_id, id DESC);
CREATE INDEX webhook_delivery_endpoint_idx ON webhook_delivery (workspace_id, endpoint_id, id DESC);
CREATE INDEX webhook_delivery_event_idx ON webhook_delivery (workspace_id, event_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS webhook_delivery;
DROP TABLE IF EXISTS outbound_event;
DROP TABLE IF EXISTS webhook_endpoint;
-- +goose StatementEnd
