-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 20：個資保護（`modules/privacy`）。
--
-- 1. `privacy_request`：當事人的個資請求（查詢、更正、停止利用、刪除）。只存查找鍵的種類與雜湊
--    （`subject_key_hash`，HMAC，不能反推），不存鍵的原文；`due_on` 是收件日加 30 天。
-- 2. `pii_restriction`：停止利用並遮蔽後，帳務單據（訂單、出貨單、發票請求、發票、平台訂單）
--    依法保留、但限制顯示：沒有老闆、會計、記帳士角色的人讀到的買方個資是 null。
-- 3. `pii_retention`：保存期滿要清除的個資欄位（`columns`）與 JSON 鍵（`json_keys`，`欄位.鍵`
--    或 `欄位.鍵.子鍵`）；`privacy.retention_sweeper`（每日 03:20）到期時只把這些值改成
--    「［已依當事人請求刪除］」（加密的載具欄位改成 null），金額、日期、單號不動。
-- 4. `privacy_export`：匯出給當事人的檔案（只含這個人的資料），24 小時內以下載代碼取用
--    （只存代碼的雜湊）。
-- 5. `erpcrm_pii_redact_ok(...)`：只能新增或送出後鎖定的表（發票請求、發票、作廢註銷紀錄）
--    在 `SET LOCAL erpcrm.pii_redact = '<公司 id>'` 下只放行：這家公司的列、這一列在
--    `pii_retention` 登記過的欄位或 JSON 鍵、舊值是字串、新值是「［已依當事人請求刪除］」
--    （名稱以 `_enc` 結尾的加密欄位改成 null），其他欄位與鍵一律不能改（preflight R-26）。
--    旗標是一般的連線設定：與 000507 的 `erpcrm.purge_company`、000511 的
--    `erpcrm.rotate_secret` 相同，前提是能直接下 SQL 的人本來就受信任。
-- 6. 三個守門函式（`evt_invoice_request_guard`、`einvoice_guard`、`einvoice_void_guard`）以 000511
--    的內容整段複製，**保留停用刪除（`erpcrm_purge_row_allowed`）與金鑰輪換（`erpcrm_rotate_*`）
--    兩段**，再加上個資清除的放行段。之後改寫這三個函式的 migration 必須保留這三段。
-- 7. `channel_order_pii_open_idx`：從未結案的平台訂單在訂單日期 365 天後也要遮蔽（preflight R-47）。
--    訂單日期是 `erpcrm_channel_ordered_at(unified, created_at)`：平台的下單時間
--    `unified.placed_at` 與建立時間較早的那個（匯入兩年前的報表，訂單日期是兩年前，不是匯入日；
--    與當事人查找的單據日期相同）。`channels.purge_pii` 依 `(訂單日期, id)` 找這些訂單，
--    從上一次停下的位置（`channel_pii_open_cursor`，只有一列的作業紀錄）之後繼續，到尾端再從頭，
--    一直遮蔽失敗的訂單不會每天佔住名額。

CREATE TABLE privacy_request (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('access', 'correction', 'stop_use', 'erasure')),
    received_on DATE NOT NULL,
    verification_note TEXT NOT NULL CHECK (char_length(verification_note) BETWEEN 1 AND 2000),
    due_on DATE NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'rejected')),
    result_note TEXT CHECK (char_length(result_note) <= 2000),
    subject_key_kind TEXT NOT NULL
        CHECK (subject_key_kind IN ('email', 'phone', 'tax_id', 'member_no', 'record_id')),
    subject_key_hash TEXT NOT NULL,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    closed_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    CHECK ((status = 'open') = (closed_at IS NULL))
);
CREATE INDEX privacy_request_company_idx ON privacy_request (company_id, status, due_on);

CREATE TABLE pii_restriction (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    request_id BIGINT REFERENCES privacy_request (id),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, target_table, target_id)
);

CREATE TABLE pii_retention (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    columns TEXT[] NOT NULL DEFAULT '{}',
    json_keys TEXT[] NOT NULL DEFAULT '{}',
    record_class TEXT NOT NULL CHECK (record_class IN ('voucher', 'book')),
    clear_after DATE NOT NULL,
    cleared_at TIMESTAMPTZ,
    request_id BIGINT REFERENCES privacy_request (id)
);
CREATE INDEX pii_retention_due_idx ON pii_retention (clear_after, id) WHERE cleared_at IS NULL;
CREATE INDEX pii_retention_target_idx ON pii_retention (company_id, target_table, target_id);

CREATE TABLE privacy_export (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    request_id BIGINT NOT NULL REFERENCES privacy_request (id),
    token_hash TEXT NOT NULL UNIQUE,
    file_data BYTEA,
    row_count INT NOT NULL CHECK (row_count >= 0),
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX privacy_export_expiry_idx ON privacy_export (expires_at) WHERE file_data IS NOT NULL;

COMMENT ON COLUMN privacy_request.subject_key_hash IS '[secret] 當事人查找鍵的 HMAC（不存原文）';
COMMENT ON COLUMN privacy_export.token_hash IS '[secret] 下載代碼的雜湊';
COMMENT ON COLUMN privacy_export.file_data IS '[secret] 匯出給當事人的暫存檔（24 小時）';

-- 下單時間一律是帶時區的 ISO 字串（`unified.placed_at`）；解析不了時只看建立時間。時區固定
-- UTC（沒有時區的字串視為 UTC，與 `records.parse_loose_instant` 相同）、日期順序固定 ISO／YMD，
-- 結果不受連線設定影響。只轉換以 `YYYY-MM-DD` 開頭的字串：`now`、`today` 這類特殊值與
-- `01/02/2026` 這類看設定決定順序的寫法一律當成解析不了（IMMUTABLE 的索引值才不會變）
CREATE FUNCTION erpcrm_channel_ordered_at(unified jsonb, created timestamptz)
RETURNS timestamptz
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
SET timezone = 'UTC'
SET datestyle = 'ISO, YMD'
SET timezone_abbreviations = 'Default'
AS $$
DECLARE
    raw text := unified ->> 'placed_at';
    placed timestamptz;
BEGIN
    -- 只接受完整的 ISO 8601（日期，或日期加時間與 Z／±hh:mm），不吃縮寫時區與 BC
    IF raw ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]+)?)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)?)?$' THEN
        BEGIN
            placed := raw::timestamptz;
        EXCEPTION WHEN others THEN
            placed := NULL;
        END;
    END IF;
    RETURN LEAST(created, placed);
END;
$$;

CREATE INDEX channel_order_pii_open_idx
    ON channel_order (erpcrm_channel_ordered_at(unified, created_at), id)
    WHERE pii_masked_at IS NULL;

CREATE TABLE channel_pii_open_cursor (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    after_at TIMESTAMPTZ NOT NULL,
    after_id UUID NOT NULL
);

-- 個資查找的次數上限（`privacy_lookup`，每個帳號在每家公司每小時）
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail', 'invite_mail_email', 'privacy_lookup'
    )
);

-- 加密的欄位或鍵（名稱以 `_enc` 結尾）清除成 null，其他改成固定的刪除字樣；舊值必須是字串
CREATE OR REPLACE FUNCTION erpcrm_pii_erased(name text, old_value jsonb, new_value jsonb)
 RETURNS boolean
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT jsonb_typeof(old_value) = 'string'
        AND new_value IS NOT NULL
        AND (
            new_value = to_jsonb('［已依當事人請求刪除］'::text)
            OR (name LIKE '%\_enc' AND jsonb_typeof(new_value) = 'null')
        )
$$;

CREATE OR REPLACE FUNCTION erpcrm_pii_redact_ok(
    tbl text, target text, company uuid, old_row jsonb, new_row jsonb
)
 RETURNS boolean
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    cols TEXT[];
    keys TEXT[];
    k TEXT;
    sub TEXT;
    changed BOOLEAN := FALSE;
BEGIN
    IF COALESCE(current_setting('erpcrm.pii_redact', true), '') <> company::text THEN
        RETURN FALSE;
    END IF;
    SELECT COALESCE(array_agg(DISTINCT c), '{}') INTO cols
        FROM pii_retention r, unnest(r.columns) c
        WHERE r.company_id = company AND r.target_table = tbl AND r.target_id = target;
    SELECT COALESCE(array_agg(DISTINCT j), '{}') INTO keys
        FROM pii_retention r, unnest(r.json_keys) j
        WHERE r.company_id = company AND r.target_table = tbl AND r.target_id = target;
    FOR k IN SELECT jsonb_object_keys(old_row) LOOP
        IF (old_row -> k) IS NOT DISTINCT FROM (new_row -> k) THEN
            CONTINUE;
        END IF;
        IF k = ANY (cols) THEN
            IF NOT erpcrm_pii_erased(k, old_row -> k, new_row -> k) THEN
                RETURN FALSE;
            END IF;
        ELSIF jsonb_typeof(old_row -> k) = 'object' AND jsonb_typeof(new_row -> k) = 'object' THEN
            -- JSON 欄位：鍵不能增減，改變的鍵都要登記過
            IF EXISTS (SELECT 1 FROM jsonb_object_keys(new_row -> k) n WHERE NOT (old_row -> k) ? n)
                OR EXISTS (
                    SELECT 1 FROM jsonb_object_keys(old_row -> k) o WHERE NOT (new_row -> k) ? o
                ) THEN
                RETURN FALSE;
            END IF;
            FOR sub IN SELECT jsonb_object_keys(old_row -> k) LOOP
                IF (old_row -> k -> sub) IS NOT DISTINCT FROM (new_row -> k -> sub) THEN
                    CONTINUE;
                END IF;
                IF NOT (k || '.' || sub) = ANY (keys)
                    OR NOT erpcrm_pii_erased(sub, old_row -> k -> sub, new_row -> k -> sub) THEN
                    RETURN FALSE;
                END IF;
            END LOOP;
        ELSE
            RETURN FALSE;
        END IF;
        changed := TRUE;
    END LOOP;
    -- 新的列不能多出欄位（同一張表不會發生，只是保險）
    IF EXISTS (SELECT 1 FROM jsonb_object_keys(new_row) n WHERE NOT old_row ? n) THEN
        RETURN FALSE;
    END IF;
    RETURN changed;
END;
$$;

CREATE OR REPLACE FUNCTION evt_invoice_request_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 content 的 carrier_id_enc 換成新的密文
    IF TG_OP = 'UPDATE'
        AND erpcrm_rotate_json_only(to_jsonb(OLD), to_jsonb(NEW), 'content', 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    -- 個資保存期滿清除（privacy.retention_sweeper，子專案 6 Task 20）：只放行登記的 content 個資鍵
    -- 改成「［已依當事人請求刪除］」（載具密文改成 null）
    IF TG_OP = 'UPDATE' AND erpcrm_pii_redact_ok(
        TG_TABLE_NAME, OLD.id::text, OLD.company_id, to_jsonb(OLD), to_jsonb(NEW)) THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
        AND (to_jsonb(NEW) - 'status' - 'invoice_no' - 'invoice_date')
            = (to_jsonb(OLD) - 'status' - 'invoice_no' - 'invoice_date') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '發票請求只能更新狀態、發票號碼與發票日期'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    editable TEXT[] := ARRAY['draft', 'queued', 'rejected'];
    locked TEXT[] := ARRAY[
        'company_id', 'kind', 'origin', 'purpose',
        'request_id', 'request_kind', 'source_kind', 'source_id', 'source_seq',
        'sales_amount', 'zero_tax_sales_amount', 'free_tax_sales_amount', 'tax_amount',
        'total_amount', 'taxable_net', 'taxable_tax',
        'buyer_tax_id', 'buyer_name', 'buyer_email', 'buyer_address',
        'carrier_type', 'carrier_id_enc', 'donate_npoban', 'print_mark',
        'tax_type', 'zero_tax_reason', 'customs_clearance_mark'
    ];
    col TEXT;
    sent BOOLEAN;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION '發票不能刪除，請以作廢、註銷重開或折讓更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 carrier_id_enc 換成新的密文
    IF erpcrm_rotate_column_only(to_jsonb(OLD), to_jsonb(NEW), 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    -- 個資保存期滿清除（privacy.retention_sweeper，子專案 6 Task 20）：只放行登記的買方欄位改成
    -- 「［已依當事人請求刪除］」（載具密文改成 null）
    IF erpcrm_pii_redact_ok(
        TG_TABLE_NAME, OLD.id::text, OLD.company_id, to_jsonb(OLD), to_jsonb(NEW)) THEN
        RETURN NEW;
    END IF;
    IF (OLD.number IS NOT NULL AND NEW.number IS DISTINCT FROM OLD.number)
        OR (OLD.random_number IS NOT NULL AND NEW.random_number IS DISTINCT FROM OLD.random_number)
        OR (OLD.issued_at IS NOT NULL AND NEW.issued_at IS DISTINCT FROM OLD.issued_at) THEN
        RAISE EXCEPTION '發票號碼、隨機碼與開立時間寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    sent := OLD.number IS NOT NULL OR NOT (OLD.status = ANY (editable));
    IF NOT sent THEN
        RETURN NEW;
    END IF;
    IF NEW.status = ANY (editable)
        AND NOT (OLD.status = 'issuing' AND OLD.number IS NULL AND NEW.status <> 'draft') THEN
        RAISE EXCEPTION '已送出的發票不能退回尚未送出的狀態，請以作廢、註銷重開或折讓更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.period IS NOT NULL AND NEW.period IS DISTINCT FROM OLD.period THEN
        RAISE EXCEPTION '已送出的發票不能修改期別'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '已送出的發票不能修改金額、買方、載具、稅別或來源，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_void_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'kind', 'reason', 'requested_by', 'request_id', 'corrections',
        'created_at'
    ];
    col TEXT;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 corrections 的 carrier_id_enc 換成新的密文
    IF TG_OP = 'UPDATE'
        AND erpcrm_rotate_json_only(to_jsonb(OLD), to_jsonb(NEW), 'corrections', 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    -- 個資保存期滿清除（privacy.retention_sweeper，子專案 6 Task 20）：只放行登記的 corrections
    -- 個資鍵改成「［已依當事人請求刪除］」（載具密文改成 null）
    IF TG_OP = 'UPDATE' AND erpcrm_pii_redact_ok(
        TG_TABLE_NAME, OLD.id::text, OLD.company_id, to_jsonb(OLD), to_jsonb(NEW)) THEN
        RETURN NEW;
    END IF;
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '作廢或註銷的紀錄建立後不能修改發票、種類、原因或更正內容'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF OLD.done_at IS NOT NULL AND NEW.done_at IS DISTINCT FROM OLD.done_at THEN
        RAISE EXCEPTION '作廢或註銷的完成時間寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('done', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已完成或已撤回的作廢、註銷紀錄不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status = 'rejected' AND NEW.status NOT IN ('rejected', 'withdrawn') THEN
        RAISE EXCEPTION '被退回的作廢、註銷紀錄不能重新送出，請重新申請作廢或註銷'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 三個守門函式還原成 000511 的內容（保留停用刪除與金鑰輪換兩段）
CREATE OR REPLACE FUNCTION evt_invoice_request_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 content 的 carrier_id_enc 換成新的密文
    IF TG_OP = 'UPDATE'
        AND erpcrm_rotate_json_only(to_jsonb(OLD), to_jsonb(NEW), 'content', 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
        AND (to_jsonb(NEW) - 'status' - 'invoice_no' - 'invoice_date')
            = (to_jsonb(OLD) - 'status' - 'invoice_no' - 'invoice_date') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '發票請求只能更新狀態、發票號碼與發票日期'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    editable TEXT[] := ARRAY['draft', 'queued', 'rejected'];
    locked TEXT[] := ARRAY[
        'company_id', 'kind', 'origin', 'purpose',
        'request_id', 'request_kind', 'source_kind', 'source_id', 'source_seq',
        'sales_amount', 'zero_tax_sales_amount', 'free_tax_sales_amount', 'tax_amount',
        'total_amount', 'taxable_net', 'taxable_tax',
        'buyer_tax_id', 'buyer_name', 'buyer_email', 'buyer_address',
        'carrier_type', 'carrier_id_enc', 'donate_npoban', 'print_mark',
        'tax_type', 'zero_tax_reason', 'customs_clearance_mark'
    ];
    col TEXT;
    sent BOOLEAN;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION '發票不能刪除，請以作廢、註銷重開或折讓更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 carrier_id_enc 換成新的密文
    IF erpcrm_rotate_column_only(to_jsonb(OLD), to_jsonb(NEW), 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    IF (OLD.number IS NOT NULL AND NEW.number IS DISTINCT FROM OLD.number)
        OR (OLD.random_number IS NOT NULL AND NEW.random_number IS DISTINCT FROM OLD.random_number)
        OR (OLD.issued_at IS NOT NULL AND NEW.issued_at IS DISTINCT FROM OLD.issued_at) THEN
        RAISE EXCEPTION '發票號碼、隨機碼與開立時間寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    sent := OLD.number IS NOT NULL OR NOT (OLD.status = ANY (editable));
    IF NOT sent THEN
        RETURN NEW;
    END IF;
    IF NEW.status = ANY (editable)
        AND NOT (OLD.status = 'issuing' AND OLD.number IS NULL AND NEW.status <> 'draft') THEN
        RAISE EXCEPTION '已送出的發票不能退回尚未送出的狀態，請以作廢、註銷重開或折讓更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.period IS NOT NULL AND NEW.period IS DISTINCT FROM OLD.period THEN
        RAISE EXCEPTION '已送出的發票不能修改期別'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '已送出的發票不能修改金額、買方、載具、稅別或來源，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_void_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'kind', 'reason', 'requested_by', 'request_id', 'corrections',
        'created_at'
    ];
    col TEXT;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    -- 金鑰輪換（rotate-secret，子專案 6 Task 19）：只放行 corrections 的 carrier_id_enc 換成新的密文
    IF TG_OP = 'UPDATE'
        AND erpcrm_rotate_json_only(to_jsonb(OLD), to_jsonb(NEW), 'corrections', 'carrier_id_enc') THEN
        RETURN NEW;
    END IF;
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '作廢或註銷的紀錄建立後不能修改發票、種類、原因或更正內容'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF OLD.done_at IS NOT NULL AND NEW.done_at IS DISTINCT FROM OLD.done_at THEN
        RAISE EXCEPTION '作廢或註銷的完成時間寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('done', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已完成或已撤回的作廢、註銷紀錄不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status = 'rejected' AND NEW.status NOT IN ('rejected', 'withdrawn') THEN
        RAISE EXCEPTION '被退回的作廢、註銷紀錄不能重新送出，請重新申請作廢或註銷'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

DROP FUNCTION IF EXISTS erpcrm_pii_redact_ok(text, text, uuid, jsonb, jsonb);
DROP FUNCTION IF EXISTS erpcrm_pii_erased(text, jsonb, jsonb);
DELETE FROM login_attempt WHERE scope = 'privacy_lookup';
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail', 'invite_mail_email'
    )
);
DROP TABLE IF EXISTS channel_pii_open_cursor;
DROP INDEX IF EXISTS channel_order_pii_open_idx;
DROP FUNCTION IF EXISTS erpcrm_channel_ordered_at(jsonb, timestamptz);
DROP TABLE IF EXISTS privacy_export;
DROP TABLE IF EXISTS pii_retention;
DROP TABLE IF EXISTS pii_restriction;
DROP TABLE IF EXISTS privacy_request;
-- +goose StatementEnd
