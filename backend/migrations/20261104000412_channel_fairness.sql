-- +goose Up
-- +goose StatementBegin
-- 子專案 5 最終修正：背景工作的公平性。
--
-- - webhook_endpoint.consecutive_failures／probe_after：端點斷路器（`developer/delivery.py`）。
--   連續送不到 `BREAKER_AFTER` 次之後，同一個端點同時只送一筆「探測」：probe_after 是下一次可以
--   探測的時間（探測送出期間是探測的租期，探測失敗後是冷卻期）；其他投遞順延到這個時間，不實際
--   送出、不算重試次數。送達時兩欄歸零。
-- - channel_pii_cursor：個資遮蔽排程（`channels.purge_pii`）上一次停下的位置 `(updated_at, id)`。
--   下一次從它之後繼續，到尾端再從頭開始；遮蔽失敗的訂單不會一直佔住每次的前段名額。
--   只有一列（singleton），作業紀錄，不是業務資料。
ALTER TABLE webhook_endpoint
    ADD COLUMN consecutive_failures INT NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    ADD COLUMN probe_after TIMESTAMPTZ;

CREATE TABLE channel_pii_cursor (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    after_updated_at TIMESTAMPTZ NOT NULL,
    after_id UUID NOT NULL
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS channel_pii_cursor;
ALTER TABLE webhook_endpoint DROP COLUMN IF EXISTS consecutive_failures,
    DROP COLUMN IF EXISTS probe_after;
-- +goose StatementEnd
