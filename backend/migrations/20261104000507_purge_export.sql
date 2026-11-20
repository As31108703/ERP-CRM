-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 10：停止訂閱後的完整資料匯出包、停用期滿刪除與統一編號釋出（細部設計 §5.5.6）。
--
-- 1. `erpcrm_purge_allowed(company)`：這個交易是否正在刪除 `company`（`billing.purge` 在刪除的
--    交易內 `SET LOCAL erpcrm.purge_company = '<id>'`）。`erpcrm_purge_row_allowed(schema, table,
--    old)` 判斷被刪的列屬於那家公司：列本身有 `company_id`／`workspace_id` 時直接比對（同一個
--    trigger 函式服務兩種欄位名稱的表，preflight R-25）；沒有公司欄位的明細表（例如
--    `einvoice_line`）沿外鍵找上層列的公司（由 `pg_constraint` 推得，不列表名）。旗標只放行
--    那一家公司的列，別家公司的列與沒有旗標的刪除照樣被拒絕。
-- 2. 改寫所有「只能新增／拒絕刪除」的列層級 trigger 函式（`pg_trigger` 列舉，preflight R-25），
--    在最前面先呼叫它：刪除時旗標符合就放行，其餘行為不變（TRUNCATE 照樣拒絕）。
--    依 `SELECT DISTINCT tgfoid::regproc FROM pg_trigger WHERE NOT tgisinternal AND tgtype & 1 = 1`
--    （列層級，平台稽核 `platform_audit_log_immutable` 除外：平台稽核要保留）共 23 個：
--      acc_bank_line_guard、acc_item_match_guard、acc_payout_append_only、acc_payout_match_guard、
--      acc_posting_log_guard、acc_question_guard、acc_voucher_guard、acc_voucher_line_guard、
--      audit_log_immutable、channel_order_revision_guard、consignment_event_guard、
--      einvoice_allowance_guard、einvoice_allowance_line_guard、einvoice_channel_mode_guard、
--      einvoice_guard、einvoice_line_guard、einvoice_no_delete、einvoice_setting_guard、
--      einvoice_void_guard、evt_business_event_immutable、evt_invoice_request_guard、
--      integration_credential_no_delete（子專案 4 T1 的「金鑰不能刪除」，停用刪除時放行）、
--      inv_move_guard。
--    其中折讓單、作廢紀錄與折讓明細的函式目前只用在 UPDATE（或 INSERT），一併加上，之後有人把
--    DELETE 加進 trigger 也不會擋住刪除。**之後的 migration 以 CREATE OR REPLACE 改寫這些函式時
--    必須保留這一段（preflight R-26：Task 19、20 的 511、513）**；新的只能新增表也要照做，
--    `tests/launch/test_cancel_export_purge.py::test_every_append_only_trigger_supports_purge`
--    會檢查。
-- 3. `company_export`：完整資料匯出包（背景產生，72 小時內只有 owner 可以下載）。
-- 4. `billing_company_record`：刪除後保留的最小紀錄（公司名稱、統一編號、刪除時間與各表刪除
--    筆數）。這是我們自己的紀錄，不設外鍵。
-- 5. `workspace.tax_id_released_at`：統一編號已釋出（刪除或平台釋出）的公司不再占用統一編號，
--    唯一索引改為只看未釋出的公司（計畫裁定 17）。
-- 6. `evt_consumer_cursor.paused_until`：讀取方對停用（`cancelled`）或停權的公司暫停到這個時間，
--    不每 5 秒重試（Task 1 的轉交事項）。
-- 7. `bg_job.deferred_at`：延後的工作（修正回合 1 m-6）；欄位說明的 `[secret]`／`[not secret]`
--    標記（修正回合 1 m-4），見檔案最後。

-- 旗標之外再看訂閱（修正回合 1 m-1）：只有停用、試用到期唯讀或統一編號已釋出的暫停、而且有
-- 刪除日期的公司可以被刪，誤設的旗標碰不到使用中的公司。刪除日期是否已到由 `billing.purge` 以
-- 應用程式的時鐘在鎖內判斷（與每日排程同一個時鐘），這裡不重複比對資料庫的時間。
CREATE FUNCTION erpcrm_purge_allowed(company UUID) RETURNS BOOLEAN
LANGUAGE sql STABLE AS $$
    SELECT company IS NOT NULL
       AND COALESCE(current_setting('erpcrm.purge_company', true), '') = company::text
       AND EXISTS (
           SELECT 1 FROM billing_subscription s
           WHERE s.company_id = company AND s.purge_after IS NOT NULL
             AND (s.status = 'cancelled'
                  OR (s.status = 'read_only' AND s.read_only_reason = 'trial_expired')
                  OR (s.status = 'suspended' AND s.suspended_reason = 'tax_id_released'))
       )
$$;

CREATE FUNCTION erpcrm_purge_row_allowed(tbl_schema NAME, tbl NAME, old JSONB) RETURNS BOOLEAN
LANGUAGE plpgsql STABLE AS $$
DECLARE
    target TEXT := COALESCE(current_setting('erpcrm.purge_company', true), '');
    owner_id TEXT;
    fk RECORD;
    parent JSONB;
BEGIN
    IF target = '' OR old IS NULL THEN
        RETURN false;
    END IF;
    owner_id := COALESCE(old ->> 'company_id', old ->> 'workspace_id');
    IF owner_id IS NOT NULL THEN
        RETURN erpcrm_purge_allowed(owner_id::uuid);
    END IF;
    -- 沒有公司欄位的明細表：沿單一欄位的外鍵找上層列（上層列在明細之後才刪，這時還在）
    FOR fk IN
        SELECT pc.relname AS parent_table, a.attname AS col, pa.attname AS ref,
               format_type(pa.atttypid, pa.atttypmod) AS ref_type
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class pc ON pc.oid = con.confrelid
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = con.conkey[1]
        JOIN pg_attribute pa ON pa.attrelid = con.confrelid AND pa.attnum = con.confkey[1]
        WHERE con.contype = 'f' AND n.nspname = 'public' AND c.relname = tbl
          AND cardinality(con.conkey) = 1 AND con.confrelid <> con.conrelid
    LOOP
        IF old ->> fk.col IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('SELECT to_jsonb(p) FROM %I.%I p WHERE p.%I = CAST($1 AS %s)',
                       tbl_schema, fk.parent_table, fk.ref, fk.ref_type)
            INTO parent USING old ->> fk.col;
        IF parent IS NOT NULL
            AND erpcrm_purge_row_allowed(tbl_schema, fk.parent_table, parent) THEN
            RETURN true;
        END IF;
    END LOOP;
    RETURN false;
END;
$$;

CREATE OR REPLACE FUNCTION acc_bank_line_guard()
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
    RAISE EXCEPTION '銀行明細不能刪除，請以「忽略」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_item_match_guard()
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
    IF TG_OP = 'UPDATE' AND OLD.voided_at IS NULL AND NEW.voided_at IS NOT NULL
        AND (to_jsonb(NEW) - 'voided_at') = (to_jsonb(OLD) - 'voided_at') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '沖帳紀錄不能修改或刪除，請以取消沖帳處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_payout_append_only()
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
    RAISE EXCEPTION '撥款資料只能新增：內容有變動時請寫入新版本'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_payout_match_guard()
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
    RAISE EXCEPTION '撥款入帳紀錄不能刪除，請以「重做撥款入帳」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_posting_log_guard()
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
    RAISE EXCEPTION '入帳紀錄不能刪除' USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_question_guard()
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
    RAISE EXCEPTION '記帳士的詢問與回覆不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_voucher_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    allowed TEXT[] := ARRAY[
        'status', 'review_status', 'reviewed_by', 'reviewed_at', 'reviewer_firm_id',
        'reversed_by_voucher_id', 'row_version', 'updated_at', 'warnings'
    ];
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF NEW.status = OLD.status
            AND (to_jsonb(NEW) - allowed) = (to_jsonb(OLD) - allowed) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '已過帳的傳票不能修改金額、科目或日期，請以沖回或調整更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '傳票不能刪除，請以作廢（草稿）或沖回更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_voucher_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    old_status TEXT;
    new_status TEXT;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION '傳票明細不能刪除' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO old_status FROM acc_voucher
            WHERE company_id = OLD.company_id AND id = OLD.voucher_id;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status INTO new_status FROM acc_voucher
            WHERE company_id = NEW.company_id AND id = NEW.voucher_id;
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF new_status = 'draft' THEN
            RETURN NEW;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF old_status = 'draft' THEN
            RETURN OLD;
        END IF;
    ELSE
        IF old_status = 'draft' AND new_status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF (to_jsonb(NEW) - 'open_item_id') = (to_jsonb(OLD) - 'open_item_id') THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION '已過帳傳票的明細不能新增、修改或刪除，請以沖回或調整更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION audit_log_immutable()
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
    RAISE EXCEPTION '稽核紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION channel_order_revision_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    old_hint JSONB;
    new_hint JSONB;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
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

CREATE OR REPLACE FUNCTION consignment_event_guard()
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
    RAISE EXCEPTION '貨態紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_allowance_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'allowance_number', 'source_kind', 'source_id', 'request_id',
        'tax_type', 'amount', 'tax_amount', 'total', 'reason', 'created_at'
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
            RAISE EXCEPTION '折讓單建立後不能修改金額、稅別、原發票或來源，請作廢後重新開立'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF (OLD.issued_at IS NOT NULL AND NEW.issued_at IS DISTINCT FROM OLD.issued_at)
        OR (OLD.period IS NOT NULL AND NEW.period IS DISTINCT FROM OLD.period)
        OR (OLD.provider_allowance_no IS NOT NULL
            AND NEW.provider_allowance_no IS DISTINCT FROM OLD.provider_allowance_no) THEN
        RAISE EXCEPTION '折讓單的開立時間、期別與加值中心折讓單號寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('voided', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已作廢或已撤回的折讓單不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.issued_at IS NOT NULL
        AND NEW.status IN ('queued', 'issuing', 'rejected', 'withdrawn') THEN
        RAISE EXCEPTION '已開立的折讓單不能退回尚未開立的狀態，請以作廢更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_allowance_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    generation INT;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION '折讓單明細不能修改，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT send_generation INTO generation FROM einvoice_allowance WHERE id = NEW.allowance_id;
    IF generation IS NULL OR generation <> 0 THEN
        RAISE EXCEPTION '已送出的折讓單不能新增明細，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_channel_mode_guard()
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
    RAISE EXCEPTION '通路發票模式只能新增，請新增一筆新的生效設定'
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

CREATE OR REPLACE FUNCTION einvoice_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    editable TEXT[] := ARRAY['draft', 'queued', 'rejected'];
    parent_status TEXT;
    parent_number TEXT;
BEGIN
    -- 停用期滿刪除整家公司（billing.purge）時放行這家公司的列
    IF TG_OP = 'DELETE' THEN
        IF erpcrm_purge_row_allowed(TG_TABLE_SCHEMA, TG_TABLE_NAME, to_jsonb(OLD)) THEN
            RETURN OLD;
        END IF;
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status, number INTO parent_status, parent_number
            FROM einvoice WHERE id = OLD.invoice_id FOR SHARE;
        IF parent_status IS NULL OR NOT (parent_status = ANY (editable))
            OR parent_number IS NOT NULL THEN
            RAISE EXCEPTION '已送出發票的明細不能修改或刪除，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status, number INTO parent_status, parent_number
            FROM einvoice WHERE id = NEW.invoice_id FOR SHARE;
        IF parent_status IS NULL OR NOT (parent_status = ANY (editable))
            OR parent_number IS NOT NULL THEN
            RAISE EXCEPTION '已送出的發票不能新增或修改明細，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    RETURN OLD;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_no_delete()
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
    RAISE EXCEPTION '電子發票的資料不能刪除，請以作廢、註銷重開或折讓更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_setting_guard()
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
    IF NOT EXISTS (SELECT 1 FROM workspace WHERE id = OLD.company_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '電子發票設定不能刪除；要停用請在設定中暫停'
        USING ERRCODE = 'insufficient_privilege';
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

CREATE OR REPLACE FUNCTION evt_business_event_immutable()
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
    RAISE EXCEPTION '事件紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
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
    IF TG_OP = 'UPDATE'
        AND (to_jsonb(NEW) - 'status' - 'invoice_no' - 'invoice_date')
            = (to_jsonb(OLD) - 'status' - 'invoice_no' - 'invoice_date') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '發票請求只能更新狀態、發票號碼與發票日期'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION integration_credential_no_delete()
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
    RAISE EXCEPTION '外部服務金鑰不能刪除，請改為重新輸入'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION inv_move_guard()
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
       AND current_setting('erp.cost_writer', true) = 'on'
       AND (to_jsonb(NEW) - 'cost_minor') = (to_jsonb(OLD) - 'cost_minor') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '庫存異動只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TABLE company_export (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    requested_by UUID REFERENCES account (id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'ready', 'expired', 'failed')),
    file_path TEXT,
    sha256 TEXT,
    size_bytes BIGINT,
    row_count BIGINT,
    error_code TEXT,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ,
    CHECK (status <> 'ready' OR (file_path IS NOT NULL AND sha256 IS NOT NULL
                                 AND expires_at IS NOT NULL))
);
CREATE INDEX company_export_company_idx ON company_export (company_id, created_at DESC);

CREATE TABLE billing_company_record (
    company_id UUID PRIMARY KEY,
    company_name TEXT NOT NULL,
    tax_id TEXT,
    closed_at TIMESTAMPTZ NOT NULL,
    purged_counts JSONB NOT NULL
);

ALTER TABLE workspace ADD COLUMN tax_id_released_at TIMESTAMPTZ;
DROP INDEX workspace_tax_id_idx;
CREATE UNIQUE INDEX workspace_tax_id_idx ON workspace (tax_id)
    WHERE tax_id IS NOT NULL AND tax_id_released_at IS NULL;

ALTER TABLE evt_consumer_cursor ADD COLUMN paused_until TIMESTAMPTZ;

-- 因公司唯讀、停用或停權而延後的工作（`jobs.Deferred`）記下延後的時間；付款恢復或解除停權時
-- 只把這些工作提前（`jobs.release_deferred`，修正回合 1 m-6），本來就排在以後的工作不動。
ALTER TABLE bg_job ADD COLUMN deferred_at TIMESTAMPTZ;

-- 欄位是否為密鑰（修正回合 1 m-4）：完整資料匯出包不輸出欄位說明以 `[secret]` 開頭的欄位；
-- 名稱看起來像密鑰、其實不是的欄位以 `[not secret]` 標明。新增的欄位名稱像密鑰時必須二選一，
-- `tests/launch/test_cancel_export_purge.py::test_secret_like_columns_are_marked` 會檢查。
COMMENT ON COLUMN api_key.secret_hash IS '[secret] API 金鑰的雜湊';
COMMENT ON COLUMN cvs_map_session.token_hash IS '[secret] 超商地圖選店的一次性憑證雜湊';
COMMENT ON COLUMN dev_sandbox_cvs_session.token_hash IS '[secret] 沙盒超商地圖選店的一次性憑證雜湊';
COMMENT ON COLUMN einvoice.carrier_id_enc IS '[secret] 加密的載具號碼';
COMMENT ON COLUMN sal_order.carrier_id_enc IS '[secret] 加密的載具號碼';
COMMENT ON COLUMN integration_credential.ciphertext IS '[secret] 加密的外部服務金鑰';
COMMENT ON COLUMN invitation.token_hash IS '[secret] 邀請連結憑證的雜湊';
COMMENT ON COLUMN logistics_account.route_token IS '[secret] 物流回呼網址的路由憑證';
COMMENT ON COLUMN webhook_endpoint.secret_enc IS '[secret] 加密的 webhook 簽章密鑰';
COMMENT ON COLUMN webhook_endpoint.previous_secret_enc IS '[secret] 加密的前一把 webhook 簽章密鑰';
COMMENT ON COLUMN acc_bank_line.line_key IS '[not secret] 銀行明細的去重鍵';
COMMENT ON COLUMN acc_channel_settlement.statement_key IS '[not secret] 撥款報表的去重鍵';
COMMENT ON COLUMN acc_payout_statement.statement_key IS '[not secret] 撥款報表的去重鍵';
COMMENT ON COLUMN acc_payout_statement.content_hash IS '[not secret] 報表檔案內容的雜湊（比對重複上傳）';
COMMENT ON COLUMN bg_job.dedup_key IS '[not secret] 背景工作的去重鍵';
COMMENT ON COLUMN billing_reminder_log.period_key IS '[not secret] 提醒信的期間鍵';
COMMENT ON COLUMN engagement_invite.invitee_key IS '[not secret] 受邀者的比對鍵';
COMMENT ON COLUMN imp_format.header_hash IS '[not secret] 匯入檔表頭的雜湊（辨識格式）';
COMMENT ON COLUMN inbound_event.dedup_key IS '[not secret] 進站事件的去重鍵';
COMMENT ON COLUMN outbound_event.dedup_key IS '[not secret] 出站事件的去重鍵';
COMMENT ON COLUMN inv_balance.lot_key IS '[not secret] 批號的比對鍵';
COMMENT ON COLUMN inv_item.code_key IS '[not secret] 編號的比對鍵';
COMMENT ON COLUMN inv_lot.lot_no_key IS '[not secret] 批號的比對鍵';
COMMENT ON COLUMN inv_warehouse.code_key IS '[not secret] 編號的比對鍵';
COMMENT ON COLUMN invitation.email_key IS '[not secret] email 的比對鍵';
COMMENT ON COLUMN party_trade_profile.code_key IS '[not secret] 編號的比對鍵';
COMMENT ON COLUMN rtl_member.member_no_key IS '[not secret] 會員編號的比對鍵';
COMMENT ON COLUMN rtl_member.phone_key IS '[not secret] 電話的比對鍵';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE bg_job DROP COLUMN IF EXISTS deferred_at;
ALTER TABLE evt_consumer_cursor DROP COLUMN IF EXISTS paused_until;
DROP INDEX IF EXISTS workspace_tax_id_idx;
CREATE UNIQUE INDEX workspace_tax_id_idx ON workspace (tax_id) WHERE tax_id IS NOT NULL;
ALTER TABLE workspace DROP COLUMN IF EXISTS tax_id_released_at;
DROP TABLE IF EXISTS billing_company_record;
DROP TABLE IF EXISTS company_export;

-- 還原改寫前的 trigger 函式
CREATE OR REPLACE FUNCTION acc_bank_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '銀行明細不能刪除，請以「忽略」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_item_match_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.voided_at IS NULL AND NEW.voided_at IS NOT NULL
        AND (to_jsonb(NEW) - 'voided_at') = (to_jsonb(OLD) - 'voided_at') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '沖帳紀錄不能修改或刪除，請以取消沖帳處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_payout_append_only()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '撥款資料只能新增：內容有變動時請寫入新版本'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_payout_match_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '撥款入帳紀錄不能刪除，請以「重做撥款入帳」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_posting_log_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '入帳紀錄不能刪除' USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_question_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '記帳士的詢問與回覆不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_voucher_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    allowed TEXT[] := ARRAY[
        'status', 'review_status', 'reviewed_by', 'reviewed_at', 'reviewer_firm_id',
        'reversed_by_voucher_id', 'row_version', 'updated_at', 'warnings'
    ];
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF NEW.status = OLD.status
            AND (to_jsonb(NEW) - allowed) = (to_jsonb(OLD) - allowed) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '已過帳的傳票不能修改金額、科目或日期，請以沖回或調整更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '傳票不能刪除，請以作廢（草稿）或沖回更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION acc_voucher_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    old_status TEXT;
    new_status TEXT;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION '傳票明細不能刪除' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO old_status FROM acc_voucher
            WHERE company_id = OLD.company_id AND id = OLD.voucher_id;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status INTO new_status FROM acc_voucher
            WHERE company_id = NEW.company_id AND id = NEW.voucher_id;
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF new_status = 'draft' THEN
            RETURN NEW;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF old_status = 'draft' THEN
            RETURN OLD;
        END IF;
    ELSE
        IF old_status = 'draft' AND new_status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF (to_jsonb(NEW) - 'open_item_id') = (to_jsonb(OLD) - 'open_item_id') THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION '已過帳傳票的明細不能新增、修改或刪除，請以沖回或調整更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION audit_log_immutable()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '稽核紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION channel_order_revision_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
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

CREATE OR REPLACE FUNCTION consignment_event_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '貨態紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_allowance_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'allowance_number', 'source_kind', 'source_id', 'request_id',
        'tax_type', 'amount', 'tax_amount', 'total', 'reason', 'created_at'
    ];
    col TEXT;
BEGIN
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '折讓單建立後不能修改金額、稅別、原發票或來源，請作廢後重新開立'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF (OLD.issued_at IS NOT NULL AND NEW.issued_at IS DISTINCT FROM OLD.issued_at)
        OR (OLD.period IS NOT NULL AND NEW.period IS DISTINCT FROM OLD.period)
        OR (OLD.provider_allowance_no IS NOT NULL
            AND NEW.provider_allowance_no IS DISTINCT FROM OLD.provider_allowance_no) THEN
        RAISE EXCEPTION '折讓單的開立時間、期別與加值中心折讓單號寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('voided', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已作廢或已撤回的折讓單不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.issued_at IS NOT NULL
        AND NEW.status IN ('queued', 'issuing', 'rejected', 'withdrawn') THEN
        RAISE EXCEPTION '已開立的折讓單不能退回尚未開立的狀態，請以作廢更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_allowance_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    generation INT;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION '折讓單明細不能修改，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT send_generation INTO generation FROM einvoice_allowance WHERE id = NEW.allowance_id;
    IF generation IS NULL OR generation <> 0 THEN
        RAISE EXCEPTION '已送出的折讓單不能新增明細，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_channel_mode_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '通路發票模式只能新增，請新增一筆新的生效設定'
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

CREATE OR REPLACE FUNCTION einvoice_line_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    editable TEXT[] := ARRAY['draft', 'queued', 'rejected'];
    parent_status TEXT;
    parent_number TEXT;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status, number INTO parent_status, parent_number
            FROM einvoice WHERE id = OLD.invoice_id FOR SHARE;
        IF parent_status IS NULL OR NOT (parent_status = ANY (editable))
            OR parent_number IS NOT NULL THEN
            RAISE EXCEPTION '已送出發票的明細不能修改或刪除，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status, number INTO parent_status, parent_number
            FROM einvoice WHERE id = NEW.invoice_id FOR SHARE;
        IF parent_status IS NULL OR NOT (parent_status = ANY (editable))
            OR parent_number IS NOT NULL THEN
            RAISE EXCEPTION '已送出的發票不能新增或修改明細，請以作廢、註銷重開或折讓更正'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    RETURN OLD;
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_no_delete()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '電子發票的資料不能刪除，請以作廢、註銷重開或折讓更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION einvoice_setting_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM workspace WHERE id = OLD.company_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '電子發票設定不能刪除；要停用請在設定中暫停'
        USING ERRCODE = 'insufficient_privilege';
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

CREATE OR REPLACE FUNCTION evt_business_event_immutable()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '事件紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION evt_invoice_request_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'UPDATE'
        AND (to_jsonb(NEW) - 'status' - 'invoice_no' - 'invoice_date')
            = (to_jsonb(OLD) - 'status' - 'invoice_no' - 'invoice_date') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '發票請求只能更新狀態、發票號碼與發票日期'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION integration_credential_no_delete()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '外部服務金鑰不能刪除，請改為重新輸入'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE OR REPLACE FUNCTION inv_move_guard()
 RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'UPDATE'
       AND current_setting('erp.cost_writer', true) = 'on'
       AND (to_jsonb(NEW) - 'cost_minor') = (to_jsonb(OLD) - 'cost_minor') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '庫存異動只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

DROP FUNCTION IF EXISTS erpcrm_purge_row_allowed(NAME, NAME, JSONB);
DROP FUNCTION IF EXISTS erpcrm_purge_allowed(UUID);
-- +goose StatementEnd
