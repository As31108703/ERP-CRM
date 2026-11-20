-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 19：全系統金鑰輪換（`python -m src.cli rotate-secret`，`modules/ops/rotate.py`）。
--
-- 1. `account.backup_codes_key_id`：計算備用碼時 `APP__SECRET_KEY` 的指紋（`secretbox.key_id`，
--    金鑰衍生值的前 8 位元組，不能反推金鑰；換了金鑰就不同，不必由人維護版本號）。備用碼是
--    HMAC，無法重新計算，輪換後由使用者重新產生；`rotate-secret` 統計指紋不是目前金鑰的帳號。
--    既有的列是 NULL（在這之前產生，視為舊金鑰；沒有設定舊金鑰時 `rotate-secret` 補上目前的指紋：
--    那時只有目前的金鑰驗得過任何備用碼）。
-- 2. `erpcrm_rotate_allowed()`：這個交易是否正在輪換金鑰（`rotate-secret` 在每一批的交易內
--    `SET LOCAL erpcrm.rotate_secret = 'on'`）。`erpcrm_rotate_column_only(old_row, new_row, col)` 與
--    `erpcrm_rotate_json_only(old_row, new_row, col, key)`：旗標開著、而且整列只有那一個欄位（或 JSONB
--    欄位的那一個鍵）改變、舊值是字串、新值是 Fernet 密文（`gAAAAA` 開頭）而且與舊值不同
--    （密文換密文，不能清掉、新增或換成任意字串）時為真。旗標是一般的連線設定，任何能對資料庫
--    下 SQL 的人都能設定：與 000507 的 `erpcrm.purge_company` 相同，前提是能直接下 SQL 的人本來
--    就受信任；旗標只是讓應用程式的一般寫入碰不到這些鎖定的值。
-- 3. 只能新增或送出後鎖定的表放行輪換（其他欄位、其他鍵照樣拒絕）：
--    - `evt_invoice_request_guard`：`content` 的 `carrier_id_enc`；
--    - `einvoice_guard`：已送出的發票的 `carrier_id_enc`（preflight R-26）；
--    - `einvoice_void_guard`：註銷重開的 `corrections` 的 `carrier_id_enc`。
--    三個函式以 000507 的內容為準整段複製，**保留停用刪除的放行段（`erpcrm_purge_row_allowed`）**；
--    之後的 migration（Task 20 的 513）改寫時必須同時保留刪除與輪換兩段。
--    `sal_order.carrier_id_enc` 與其他加密欄位的表沒有鎖定的 trigger，不必放行。
-- 4. 欄位說明的 `[secret]`／`[not secret]`：不在公司資料表的 TOTP 金鑰密文標為 `[secret]`；
--    兩個 bytea 欄位（使用者上傳的匯入檔、營業稅申報媒體檔）不是密鑰，標為 `[not secret]`
--    （`tests/launch/test_rotate_secret.py` 要求 `_enc`／`ciphertext` 欄位都已登記輪換、bytea
--    欄位不是已登記就是有標記）。

ALTER TABLE account ADD COLUMN backup_codes_key_id TEXT;

CREATE OR REPLACE FUNCTION erpcrm_rotate_allowed()
 RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT COALESCE(current_setting('erpcrm.rotate_secret', true), '') = 'on'
$$;

CREATE OR REPLACE FUNCTION erpcrm_rotate_column_only(old_row jsonb, new_row jsonb, col text)
 RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT erpcrm_rotate_allowed()
        AND jsonb_typeof(old_row -> col) = 'string'
        AND jsonb_typeof(new_row -> col) = 'string'
        AND (new_row ->> col) LIKE 'gAAAAA%'
        AND (new_row ->> col) <> (old_row ->> col)
        AND (old_row - col) = (new_row - col)
$$;

CREATE OR REPLACE FUNCTION erpcrm_rotate_json_only(old_row jsonb, new_row jsonb, col text, key text)
 RETURNS boolean
LANGUAGE sql
STABLE
AS $$
    SELECT erpcrm_rotate_allowed()
        AND jsonb_typeof(old_row -> col) = 'object'
        AND jsonb_typeof(new_row -> col) = 'object'
        AND jsonb_typeof(old_row -> col -> key) = 'string'
        AND jsonb_typeof(new_row -> col -> key) = 'string'
        AND (new_row -> col ->> key) LIKE 'gAAAAA%'
        AND (new_row -> col ->> key) <> (old_row -> col ->> key)
        AND (old_row - col) = (new_row - col)
        AND ((old_row -> col) - key) = ((new_row -> col) - key)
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

COMMENT ON COLUMN account.totp_secret_enc IS '[secret] 加密的兩步驟驗證金鑰';
COMMENT ON COLUMN platform_operator.totp_secret_enc IS '[secret] 加密的營運人員兩步驟驗證金鑰';
COMMENT ON COLUMN platform_invite.totp_secret_enc IS '[secret] 加密的受邀營運人員兩步驟驗證金鑰';
COMMENT ON COLUMN imp_batch.file_data IS '[not secret] 使用者上傳的匯入檔';
COMMENT ON COLUMN acc_vat_period.media_snapshot IS '[not secret] 營業稅申報媒體檔';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 還原 000507 的函式內容（只有停用刪除的放行段）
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

COMMENT ON COLUMN account.totp_secret_enc IS NULL;
COMMENT ON COLUMN platform_operator.totp_secret_enc IS NULL;
COMMENT ON COLUMN platform_invite.totp_secret_enc IS NULL;
COMMENT ON COLUMN imp_batch.file_data IS NULL;
COMMENT ON COLUMN acc_vat_period.media_snapshot IS NULL;
DROP FUNCTION IF EXISTS erpcrm_rotate_json_only(jsonb, jsonb, text, text);
DROP FUNCTION IF EXISTS erpcrm_rotate_column_only(jsonb, jsonb, text);
DROP FUNCTION IF EXISTS erpcrm_rotate_allowed();
ALTER TABLE account DROP COLUMN IF EXISTS backup_codes_key_id;
-- +goose StatementEnd
