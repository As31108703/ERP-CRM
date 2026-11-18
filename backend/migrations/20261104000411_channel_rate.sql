-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 17：平台 API 的令牌桶與修訂紀錄的個資遮蔽範圍。
--
-- - channel_rate_bucket：每個通路帳號呼叫平台 API 的令牌桶（`channels/ratelimit.py`）。tokens 是
--   目前剩下的令牌（可以是小數），updated_at 是上次補充的時間。多個工作程序共用：取令牌時鎖住這一列。
--   作業紀錄，不是業務資料。
-- - channel_order_revision_guard：訂單結案 180 天後的個資遮蔽（`channels.purge_pii`）除了 unified 的
--   buyer、recipient，也要清掉買家備註（note）與發票載具號碼（invoice_hint.carrier_id）。
--   其他欄位與 unified 的其他內容（金額、明細、狀態、來源、發票資訊的其他鍵）照樣不能改，
--   也照樣不能刪除。
CREATE TABLE channel_rate_bucket (
    channel_account_id UUID PRIMARY KEY,
    tokens NUMERIC NOT NULL CHECK (tokens >= 0),
    updated_at TIMESTAMPTZ NOT NULL
);

CREATE OR REPLACE FUNCTION channel_order_revision_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_hint JSONB;
    new_hint JSONB;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        old_hint := OLD.unified -> 'invoice_hint';
        new_hint := NEW.unified -> 'invoice_hint';
        IF jsonb_typeof(old_hint) = 'object' THEN
            old_hint := old_hint - 'carrier_id';
        END IF;
        IF jsonb_typeof(new_hint) = 'object' THEN
            new_hint := new_hint - 'carrier_id';
        END IF;
        -- 只允許遮蔽 unified 裡的買方、收件人、買家備註與發票載具號碼；其他欄位與 unified 的其他
        -- 內容（金額、明細、狀態、來源、發票資訊的其他鍵）都不能改
        IF (to_jsonb(NEW) - 'unified') IS NOT DISTINCT FROM (to_jsonb(OLD) - 'unified')
            AND (NEW.unified - 'buyer' - 'recipient' - 'note' - 'invoice_hint')
                IS NOT DISTINCT FROM (OLD.unified - 'buyer' - 'recipient' - 'note' - 'invoice_hint')
            AND new_hint IS NOT DISTINCT FROM old_hint THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '平台訂單的修訂紀錄只能新增，只有個資遮蔽可以修改內容'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '平台訂單的修訂紀錄不能刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
CREATE OR REPLACE FUNCTION channel_order_revision_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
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
DROP TABLE IF EXISTS channel_rate_bucket;
-- +goose StatementEnd
