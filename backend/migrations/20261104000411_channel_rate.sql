-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 17：平台 API 的令牌桶與修訂紀錄的個資遮蔽範圍。
--
-- - channel_rate_bucket：每個通路帳號呼叫平台 API 的令牌桶（`channels/ratelimit.py`）。tokens 是
--   目前剩下的令牌（可以是小數），updated_at 是上次補充的時間。多個工作程序共用：取令牌時鎖住這一列。
--   作業紀錄，不是業務資料。
-- - channel_order_revision_guard：訂單結案 180 天後的個資遮蔽（`channels.purge_pii`）除了 unified 的
--   buyer、recipient，也要清掉買家備註（note）與發票載具號碼（invoice_hint.carrier_id）。
--   只接受遮蔽後的值（channel_masked_party；備註與載具號碼只能改成 null），不能藉此寫入任意內容。
--   其他欄位與 unified 的其他內容（金額、明細、狀態、來源、發票資訊的其他鍵）照樣不能改，
--   也照樣不能刪除。
-- - channel_connection.poll_failures：抓單連續失敗的次數（平台錯誤時退避加長；成功時歸零）。
-- - channel_connection.ingest_failures／last_failed_order／last_failed_code：抓單或推播時因為訂單
--   本身的問題（4xx）寫不進去的張數、最近一張的平台訂單編號與錯誤碼（不記內容）；通路頁顯示，
--   那張訂單之後成功寫入或使用者恢復同步時清除。
ALTER TABLE channel_connection
    ADD COLUMN poll_failures INT NOT NULL DEFAULT 0 CHECK (poll_failures >= 0),
    ADD COLUMN ingest_failures INT NOT NULL DEFAULT 0 CHECK (ingest_failures >= 0),
    ADD COLUMN last_failed_order TEXT CHECK (char_length(last_failed_order) <= 100),
    ADD COLUMN last_failed_code TEXT CHECK (char_length(last_failed_code) <= 64);

CREATE TABLE channel_rate_bucket (
    channel_account_id UUID PRIMARY KEY,
    tokens NUMERIC NOT NULL CHECK (tokens >= 0),
    updated_at TIMESTAMPTZ NOT NULL
);

-- 遮蔽後的買方或收件人（privacy.mask_person 的樣子）：鍵只能是原本有的；姓名是 null 或「一個字
-- 加○○」、電話是 null 或「* 加末三碼」（或全是 *）、超商門市與原本相同、其他鍵一律 null
CREATE FUNCTION channel_masked_party(new_party JSONB, old_party JSONB) RETURNS BOOLEAN
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    k TEXT;
    v JSONB;
BEGIN
    IF new_party IS NOT DISTINCT FROM old_party THEN
        RETURN TRUE;
    END IF;
    IF jsonb_typeof(new_party) IS DISTINCT FROM 'object'
        OR jsonb_typeof(old_party) IS DISTINCT FROM 'object' THEN
        RETURN FALSE;
    END IF;
    FOR k, v IN SELECT * FROM jsonb_each(new_party) LOOP
        IF NOT old_party ? k THEN
            RETURN FALSE;
        END IF;
        IF k = 'cvs' THEN
            IF v IS DISTINCT FROM old_party -> 'cvs' THEN
                RETURN FALSE;
            END IF;
        ELSIF jsonb_typeof(v) = 'null' THEN
            CONTINUE;
        ELSIF k = 'name' THEN
            IF jsonb_typeof(v) <> 'string' OR (v #>> '{}') !~ '^.○○$' THEN
                RETURN FALSE;
            END IF;
        ELSIF k = 'phone' THEN
            IF jsonb_typeof(v) <> 'string' OR (v #>> '{}') !~ '^\*+([0-9]{3})?$' THEN
                RETURN FALSE;
            END IF;
        ELSE
            RETURN FALSE;
        END IF;
    END LOOP;
    RETURN TRUE;
END;
$$;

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
        -- 只允許遮蔽：unified 的買方、收件人改成遮蔽後的樣子，買家備註與發票載具號碼清空（null）；
        -- 其他欄位與 unified 的其他內容（金額、明細、狀態、來源、發票資訊的其他鍵）都不能改
        IF (to_jsonb(NEW) - 'unified') IS NOT DISTINCT FROM (to_jsonb(OLD) - 'unified')
            AND (NEW.unified - 'buyer' - 'recipient' - 'note' - 'invoice_hint')
                IS NOT DISTINCT FROM (OLD.unified - 'buyer' - 'recipient' - 'note' - 'invoice_hint')
            AND new_hint IS NOT DISTINCT FROM old_hint
            AND channel_masked_party(NEW.unified -> 'buyer', OLD.unified -> 'buyer')
            AND channel_masked_party(NEW.unified -> 'recipient', OLD.unified -> 'recipient')
            AND (NEW.unified -> 'note' IS NOT DISTINCT FROM OLD.unified -> 'note'
                OR jsonb_typeof(NEW.unified -> 'note') = 'null')
            AND (NEW.unified #> '{invoice_hint,carrier_id}'
                    IS NOT DISTINCT FROM OLD.unified #> '{invoice_hint,carrier_id}'
                OR jsonb_typeof(NEW.unified #> '{invoice_hint,carrier_id}') = 'null') THEN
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
DROP FUNCTION IF EXISTS channel_masked_party(JSONB, JSONB);
DROP TABLE IF EXISTS channel_rate_bucket;
ALTER TABLE channel_connection DROP COLUMN IF EXISTS poll_failures,
    DROP COLUMN IF EXISTS ingest_failures,
    DROP COLUMN IF EXISTS last_failed_order,
    DROP COLUMN IF EXISTS last_failed_code;
-- +goose StatementEnd
