-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 2：進站事件收件匣（物流貨態、平台推播等外部通知，`POST /api/hooks/{source}/{route_token}`）。
-- - inbound_event：驗過簽章的通知才寫入；body 是來源驗證後交出的內容（密鑰、檢查碼已由來源遮蔽或移除）。
--   同一家公司、同一來源的同一則通知（dedup_key）只存一列，重送的通知不會重複處理。dedup_key 的
--   唯一範圍含公司：別家公司以自己的金鑰簽出相同 dedup_key 的通知，也擋不掉這家公司的真通知。
--   processed_at 是處理完成的時間；attempts 是處理次數；error 是最近一次失敗的訊息（已遮蔽、截斷）。
--   作業紀錄，跟著公司一起刪除。
-- - inbound_reject：簽章不符的通知只按來源、台北日期計數，不存任何請求內容。
-- - inbound_rate：每個（來源、路由碼）在固定一分鐘視窗內的請求數（多個程序共用）。
CREATE TABLE inbound_event (
    id BIGSERIAL PRIMARY KEY,
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK (char_length(source) BETWEEN 1 AND 64),
    dedup_key TEXT NOT NULL CHECK (char_length(dedup_key) BETWEEN 1 AND 200),
    received_at TIMESTAMPTZ NOT NULL,
    body JSONB NOT NULL,
    processed_at TIMESTAMPTZ,
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    error TEXT CHECK (error IS NULL OR char_length(error) <= 512)
);
CREATE UNIQUE INDEX inbound_event_dedup_idx ON inbound_event (workspace_id, source, dedup_key);

CREATE TABLE inbound_reject (
    source TEXT NOT NULL,
    day DATE NOT NULL,
    count INT NOT NULL CHECK (count >= 0),
    PRIMARY KEY (source, day)
);

CREATE TABLE inbound_rate (
    source TEXT NOT NULL,
    route_token TEXT NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    count INT NOT NULL CHECK (count >= 0),
    PRIMARY KEY (source, route_token)
);
CREATE INDEX inbound_rate_window_idx ON inbound_rate (window_start);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS inbound_rate;
DROP TABLE IF EXISTS inbound_reject;
DROP TABLE IF EXISTS inbound_event;
-- +goose StatementEnd
