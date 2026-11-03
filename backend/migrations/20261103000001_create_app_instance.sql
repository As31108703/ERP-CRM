-- +goose Up
-- +goose StatementBegin
-- 資料庫模式標記：只有一列。啟動時寫入（已有則不動）再讀回，與 APP__MODE 比對；
-- 正式與模擬共用同一組 migration，但不能共用同一個資料庫
CREATE TABLE app_instance (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode IN ('simulation', 'production')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS app_instance;
-- +goose StatementEnd
