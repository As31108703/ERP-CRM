--
-- PostgreSQL database dump
--


-- Dumped from database version 16.16
-- Dumped by pg_dump version 16.15 (Ubuntu 16.15-0ubuntu0.24.04.1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: pgcrypto; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;


--
-- Name: EXTENSION pgcrypto; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION pgcrypto IS 'cryptographic functions';


--
-- Name: acc_bank_line_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_bank_line_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '銀行明細不能刪除，請以「忽略」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: acc_item_match_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_item_match_guard() RETURNS trigger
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


--
-- Name: acc_payout_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_payout_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '撥款資料只能新增：內容有變動時請寫入新版本'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: acc_payout_match_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_payout_match_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '撥款入帳紀錄不能刪除，請以「重做撥款入帳」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: acc_posting_log_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_posting_log_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '入帳紀錄不能刪除' USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: acc_question_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_question_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '記帳士的詢問與回覆不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: acc_voucher_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_voucher_guard() RETURNS trigger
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


--
-- Name: acc_voucher_line_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.acc_voucher_line_guard() RETURNS trigger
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


--
-- Name: audit_log_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_log_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '稽核紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: channel_masked_party(jsonb, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.channel_masked_party(new_party jsonb, old_party jsonb) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE
    AS $_$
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
$_$;


--
-- Name: channel_order_revision_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.channel_order_revision_guard() RETURNS trigger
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


--
-- Name: consignment_event_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.consignment_event_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '貨態紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: einvoice_allowance_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_allowance_guard() RETURNS trigger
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


--
-- Name: einvoice_allowance_line_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_allowance_line_guard() RETURNS trigger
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


--
-- Name: einvoice_channel_mode_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_channel_mode_guard() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '通路發票模式只能新增，請新增一筆新的生效設定'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: einvoice_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_guard() RETURNS trigger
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


--
-- Name: einvoice_line_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_line_guard() RETURNS trigger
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


--
-- Name: einvoice_no_delete(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '電子發票的資料不能刪除，請以作廢、註銷重開或折讓更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: einvoice_setting_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_setting_guard() RETURNS trigger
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


--
-- Name: einvoice_void_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.einvoice_void_guard() RETURNS trigger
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


--
-- Name: evt_business_event_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evt_business_event_immutable() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '事件紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: evt_invoice_request_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.evt_invoice_request_guard() RETURNS trigger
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


--
-- Name: integration_credential_no_delete(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.integration_credential_no_delete() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    RAISE EXCEPTION '外部服務金鑰不能刪除，請改為重新輸入'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;


--
-- Name: inv_move_guard(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.inv_move_guard() RETURNS trigger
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


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: acc_account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_account (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    code text NOT NULL,
    name text NOT NULL,
    parent_id uuid,
    level smallint NOT NULL,
    category text NOT NULL,
    normal_side text NOT NULL,
    postable boolean DEFAULT true NOT NULL,
    cost_class text,
    requires_party boolean DEFAULT false NOT NULL,
    template_code text,
    explanation text,
    channel_account_id uuid,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_account_category_check CHECK ((category = ANY (ARRAY['asset'::text, 'liability'::text, 'equity'::text, 'revenue'::text, 'cost'::text, 'expense'::text, 'non_operating'::text, 'income_tax'::text]))),
    CONSTRAINT acc_account_code_check CHECK ((code <> ''::text)),
    CONSTRAINT acc_account_cost_class_check CHECK ((cost_class = ANY (ARRAY['mfg_labor'::text, 'mfg_overhead'::text]))),
    CONSTRAINT acc_account_level_check CHECK (((level >= 1) AND (level <= 9))),
    CONSTRAINT acc_account_name_check CHECK ((name <> ''::text)),
    CONSTRAINT acc_account_normal_side_check CHECK ((normal_side = ANY (ARRAY['debit'::text, 'credit'::text]))),
    CONSTRAINT acc_account_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.acc_account ALTER COLUMN company_id SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN id SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN code SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN name SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN parent_id SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN level SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN category SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN normal_side SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN postable SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN cost_class SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN requires_party SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN template_code SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN explanation SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN channel_account_id SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN archived_at SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN row_version SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN created_at SET (pg_attver=152202627256);
ALTER TABLE ONLY public.acc_account ALTER COLUMN updated_at SET (pg_attver=152202627256);


--
-- Name: acc_account_role; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_account_role (
    company_id uuid NOT NULL,
    role text NOT NULL,
    account_id uuid NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.acc_account_role ALTER COLUMN company_id SET (pg_attver=152202699536);
ALTER TABLE ONLY public.acc_account_role ALTER COLUMN role SET (pg_attver=152202699536);
ALTER TABLE ONLY public.acc_account_role ALTER COLUMN account_id SET (pg_attver=152202699536);
ALTER TABLE ONLY public.acc_account_role ALTER COLUMN updated_at SET (pg_attver=152202699536);


--
-- Name: acc_attachment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_attachment (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    sha256 text NOT NULL,
    file_name text NOT NULL,
    mime text NOT NULL,
    size bigint NOT NULL,
    path text NOT NULL,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_attachment_file_name_check CHECK ((file_name <> ''::text)),
    CONSTRAINT acc_attachment_mime_check CHECK ((mime = ANY (ARRAY['application/pdf'::text, 'image/jpeg'::text, 'image/png'::text]))),
    CONSTRAINT acc_attachment_sha256_check CHECK ((sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT acc_attachment_size_check CHECK ((size > 0))
);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN company_id SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN id SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN sha256 SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN file_name SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN mime SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN size SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN path SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN created_by SET (pg_attver=152204012000);
ALTER TABLE ONLY public.acc_attachment ALTER COLUMN created_at SET (pg_attver=152204012000);


--
-- Name: acc_attachment_holder; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_attachment_holder (
    company_id uuid NOT NULL,
    attachment_id uuid NOT NULL,
    account_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.acc_attachment_holder ALTER COLUMN company_id SET (pg_attver=152205085048);
ALTER TABLE ONLY public.acc_attachment_holder ALTER COLUMN attachment_id SET (pg_attver=152205085048);
ALTER TABLE ONLY public.acc_attachment_holder ALTER COLUMN account_id SET (pg_attver=152205085048);
ALTER TABLE ONLY public.acc_attachment_holder ALTER COLUMN created_at SET (pg_attver=152205085048);


--
-- Name: acc_attachment_link; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_attachment_link (
    company_id uuid NOT NULL,
    owner_kind text NOT NULL,
    owner_id uuid NOT NULL,
    attachment_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_attachment_link_owner_kind_check CHECK ((owner_kind = ANY (ARRAY['voucher'::text, 'expense'::text, 'receipt'::text, 'payment'::text, 'bad_debt'::text])))
);
ALTER TABLE ONLY public.acc_attachment_link ALTER COLUMN company_id SET (pg_attver=152204048344);
ALTER TABLE ONLY public.acc_attachment_link ALTER COLUMN owner_kind SET (pg_attver=152204048344);
ALTER TABLE ONLY public.acc_attachment_link ALTER COLUMN owner_id SET (pg_attver=152204048344);
ALTER TABLE ONLY public.acc_attachment_link ALTER COLUMN attachment_id SET (pg_attver=152204048344);
ALTER TABLE ONLY public.acc_attachment_link ALTER COLUMN created_at SET (pg_attver=152204048344);


--
-- Name: acc_balance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_balance (
    id bigint NOT NULL,
    company_id uuid NOT NULL,
    account_id uuid NOT NULL,
    period text NOT NULL,
    party_kind text,
    party_id uuid,
    debit_total bigint DEFAULT 0 NOT NULL,
    credit_total bigint DEFAULT 0 NOT NULL,
    CONSTRAINT acc_balance_credit_total_check CHECK ((credit_total >= 0)),
    CONSTRAINT acc_balance_debit_total_check CHECK ((debit_total >= 0)),
    CONSTRAINT acc_balance_period_check CHECK ((period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'::text))
);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN id SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN company_id SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN account_id SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN period SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN party_kind SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN party_id SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN debit_total SET (pg_attver=152203014048);
ALTER TABLE ONLY public.acc_balance ALTER COLUMN credit_total SET (pg_attver=152203014048);


--
-- Name: acc_balance_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.acc_balance ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.acc_balance_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: acc_bank_account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_bank_account (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    bank_code character(3) NOT NULL,
    branch_code text,
    account_no text NOT NULL,
    display_name text NOT NULL,
    account_id uuid NOT NULL,
    opening_date date,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_bank_account_account_no_check CHECK ((account_no ~ '^[0-9]{6,16}$'::text)),
    CONSTRAINT acc_bank_account_bank_code_check CHECK ((bank_code ~ '^[0-9]{3}$'::text)),
    CONSTRAINT acc_bank_account_branch_code_check CHECK ((branch_code ~ '^[0-9]{1,7}$'::text)),
    CONSTRAINT acc_bank_account_display_name_check CHECK ((display_name <> ''::text)),
    CONSTRAINT acc_bank_account_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN company_id SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN id SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN bank_code SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN branch_code SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN account_no SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN display_name SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN account_id SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN opening_date SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN archived_at SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN row_version SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN created_at SET (pg_attver=152202736312);
ALTER TABLE ONLY public.acc_bank_account ALTER COLUMN updated_at SET (pg_attver=152202736312);


--
-- Name: acc_bank_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_bank_line (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    seq bigint NOT NULL,
    statement_id uuid NOT NULL,
    bank_account_id uuid NOT NULL,
    line_no integer NOT NULL,
    txn_date date NOT NULL,
    amount bigint NOT NULL,
    balance bigint,
    summary text,
    memo text,
    counterparty_account text,
    bank_txn_no text,
    line_key text NOT NULL,
    status text DEFAULT 'unmatched'::text NOT NULL,
    matched_kind text,
    matched_id uuid,
    matched_doc_no text,
    voucher_id uuid,
    transfer_to_bank_account_id uuid,
    note text,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_bank_line_amount_check CHECK ((amount <> 0)),
    CONSTRAINT acc_bank_line_check CHECK (((status = 'matched'::text) = ((matched_kind IS NOT NULL) AND (matched_id IS NOT NULL)))),
    CONSTRAINT acc_bank_line_check1 CHECK (((status <> 'ignored'::text) OR (note IS NOT NULL))),
    CONSTRAINT acc_bank_line_line_key_check CHECK (((char_length(line_key) >= 1) AND (char_length(line_key) <= 200))),
    CONSTRAINT acc_bank_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT acc_bank_line_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_bank_line_status_check CHECK ((status = ANY (ARRAY['unmatched'::text, 'matched'::text, 'ignored'::text])))
);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN company_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN seq SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN statement_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN bank_account_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN line_no SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN txn_date SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN amount SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN balance SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN summary SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN memo SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN counterparty_account SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN bank_txn_no SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN line_key SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN status SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN matched_kind SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN matched_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN matched_doc_no SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN voucher_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN transfer_to_bank_account_id SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN note SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN row_version SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN created_at SET (pg_attver=152204194592);
ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN updated_at SET (pg_attver=152204194592);


--
-- Name: acc_bank_line_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_bank_line_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_bank_line_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_bank_line_seq_seq OWNED BY public.acc_bank_line.seq;


--
-- Name: acc_bank_statement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_bank_statement (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    seq bigint NOT NULL,
    bank_account_id uuid NOT NULL,
    period_from date NOT NULL,
    period_to date NOT NULL,
    opening_balance bigint NOT NULL,
    closing_balance bigint NOT NULL,
    file_sha256 text NOT NULL,
    file_name text NOT NULL,
    batch_id uuid,
    line_count integer NOT NULL,
    imported_by uuid,
    imported_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_bank_statement_check CHECK ((period_to >= period_from)),
    CONSTRAINT acc_bank_statement_file_sha256_check CHECK ((file_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT acc_bank_statement_line_count_check CHECK ((line_count >= 0))
);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN company_id SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN id SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN seq SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN bank_account_id SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN period_from SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN period_to SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN opening_balance SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN closing_balance SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN file_sha256 SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN file_name SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN batch_id SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN line_count SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN imported_by SET (pg_attver=152204137584);
ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN imported_at SET (pg_attver=152204137584);


--
-- Name: acc_bank_statement_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_bank_statement_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_bank_statement_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_bank_statement_seq_seq OWNED BY public.acc_bank_statement.seq;


--
-- Name: acc_bank_suggestion; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_bank_suggestion (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    line_id uuid NOT NULL,
    rule_order integer NOT NULL,
    kind text NOT NULL,
    confidence text NOT NULL,
    open_item_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    doc_kind text,
    doc_id uuid,
    statement_id uuid,
    label text NOT NULL,
    reason text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_bank_suggestion_confidence_check CHECK ((confidence = ANY (ARRAY['exact'::text, 'possible'::text]))),
    CONSTRAINT acc_bank_suggestion_kind_check CHECK (((char_length(kind) >= 1) AND (char_length(kind) <= 50)))
);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN company_id SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN id SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN line_id SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN rule_order SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN kind SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN confidence SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN open_item_ids SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN doc_kind SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN doc_id SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN statement_id SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN label SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN reason SET (pg_attver=152204293208);
ALTER TABLE ONLY public.acc_bank_suggestion ALTER COLUMN created_at SET (pg_attver=152204293208);


--
-- Name: acc_channel_settlement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_channel_settlement (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    yyyymm text NOT NULL,
    total bigint NOT NULL,
    invoice_split jsonb DEFAULT '[]'::jsonb NOT NULL,
    statement_key text NOT NULL,
    payout_statement_id uuid,
    request_id bigint,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_channel_settlement_statement_key_check CHECK (((char_length(statement_key) >= 1) AND (char_length(statement_key) <= 200))),
    CONSTRAINT acc_channel_settlement_yyyymm_check CHECK ((yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN company_id SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN id SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN channel_account_id SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN yyyymm SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN total SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN invoice_split SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN statement_key SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN payout_statement_id SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN request_id SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN created_by SET (pg_attver=152204571288);
ALTER TABLE ONLY public.acc_channel_settlement ALTER COLUMN created_at SET (pg_attver=152204571288);


--
-- Name: acc_check; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_check (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    direction text NOT NULL,
    check_no text NOT NULL,
    due_date date NOT NULL,
    amount bigint NOT NULL,
    party_kind text NOT NULL,
    party_id uuid NOT NULL,
    status text DEFAULT 'holding'::text NOT NULL,
    receipt_id uuid,
    payment_id uuid,
    cleared_voucher_id uuid,
    bounced_voucher_id uuid,
    bank_account_id uuid,
    settled_on date,
    bounce_reason text,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_check_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_check_check CHECK (((direction = 'in'::text) = (receipt_id IS NOT NULL))),
    CONSTRAINT acc_check_check1 CHECK (((direction = 'out'::text) = (payment_id IS NOT NULL))),
    CONSTRAINT acc_check_check_no_check CHECK ((check_no <> ''::text)),
    CONSTRAINT acc_check_direction_check CHECK ((direction = ANY (ARRAY['in'::text, 'out'::text]))),
    CONSTRAINT acc_check_party_kind_check CHECK ((party_kind = ANY (ARRAY['customer'::text, 'supplier'::text, 'channel'::text]))),
    CONSTRAINT acc_check_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_check_status_check CHECK ((status = ANY (ARRAY['holding'::text, 'cleared'::text, 'bounced'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.acc_check ALTER COLUMN company_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN direction SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN check_no SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN due_date SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN amount SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN party_kind SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN party_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN status SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN receipt_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN payment_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN cleared_voucher_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN bounced_voucher_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN bank_account_id SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN settled_on SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN bounce_reason SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN row_version SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN created_at SET (pg_attver=152203672128);
ALTER TABLE ONLY public.acc_check ALTER COLUMN updated_at SET (pg_attver=152203672128);


--
-- Name: acc_close_ack; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_close_ack (
    company_id uuid NOT NULL,
    period text NOT NULL,
    step text NOT NULL,
    note text NOT NULL,
    acked_by uuid,
    acked_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_close_ack_period_check CHECK ((period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'::text)),
    CONSTRAINT acc_close_ack_step_check CHECK (((char_length(step) >= 1) AND (char_length(step) <= 50)))
);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN company_id SET (pg_attver=152204100464);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN period SET (pg_attver=152204100464);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN step SET (pg_attver=152204100464);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN note SET (pg_attver=152204100464);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN acked_by SET (pg_attver=152204100464);
ALTER TABLE ONLY public.acc_close_ack ALTER COLUMN acked_at SET (pg_attver=152204100464);


--
-- Name: acc_company_setting; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_company_setting (
    company_id uuid NOT NULL,
    coa_template text NOT NULL,
    fiscal_start_month smallint DEFAULT 1 NOT NULL,
    vat_cycle text DEFAULT 'bimonthly'::text NOT NULL,
    require_review_before_close boolean DEFAULT false NOT NULL,
    opening_skipped boolean DEFAULT false NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    vat_tax_registration_no text,
    vat_county_code text,
    vat_filer_mode text,
    vat_filer_id text,
    vat_filer_name text,
    vat_filer_phone_area text,
    vat_filer_phone text,
    vat_filer_phone_ext text,
    vat_agent_registration_no text,
    CONSTRAINT acc_company_setting_coa_template_check CHECK ((coa_template = ANY (ARRAY['tw-112'::text, 'tw-117'::text]))),
    CONSTRAINT acc_company_setting_fiscal_start_month_check CHECK (((fiscal_start_month >= 1) AND (fiscal_start_month <= 12))),
    CONSTRAINT acc_company_setting_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_company_setting_vat_agent_registration_no_check CHECK (((char_length(vat_agent_registration_no) >= 1) AND (char_length(vat_agent_registration_no) <= 50))),
    CONSTRAINT acc_company_setting_vat_county_code_check CHECK ((vat_county_code ~ '^[A-Z]$'::text)),
    CONSTRAINT acc_company_setting_vat_cycle_check CHECK ((vat_cycle = ANY (ARRAY['bimonthly'::text, 'monthly'::text]))),
    CONSTRAINT acc_company_setting_vat_filer_id_check CHECK ((vat_filer_id ~ '^[A-Z0-9]{10}$'::text)),
    CONSTRAINT acc_company_setting_vat_filer_mode_check CHECK ((vat_filer_mode = ANY (ARRAY['1'::text, '2'::text]))),
    CONSTRAINT acc_company_setting_vat_filer_name_check CHECK (((char_length(vat_filer_name) >= 1) AND (char_length(vat_filer_name) <= 12))),
    CONSTRAINT acc_company_setting_vat_filer_phone_area_check CHECK ((vat_filer_phone_area ~ '^[0-9]{1,4}$'::text)),
    CONSTRAINT acc_company_setting_vat_filer_phone_check CHECK ((vat_filer_phone ~ '^[0-9]{1,11}$'::text)),
    CONSTRAINT acc_company_setting_vat_filer_phone_ext_check CHECK ((vat_filer_phone_ext ~ '^[0-9]{1,5}$'::text)),
    CONSTRAINT acc_company_setting_vat_tax_registration_no_check CHECK ((vat_tax_registration_no ~ '^[0-9]{9}$'::text))
);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN company_id SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN coa_template SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN fiscal_start_month SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_cycle SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN require_review_before_close SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN opening_skipped SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN row_version SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN updated_at SET (pg_attver=152202587744);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_tax_registration_no SET (pg_attver=152204812704);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_county_code SET (pg_attver=152204813624);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_mode SET (pg_attver=152204814472);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_id SET (pg_attver=152204815088);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_name SET (pg_attver=152204815688);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_phone_area SET (pg_attver=152204816144);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_phone SET (pg_attver=152204816656);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_filer_phone_ext SET (pg_attver=152204817576);
ALTER TABLE ONLY public.acc_company_setting ALTER COLUMN vat_agent_registration_no SET (pg_attver=152204818176);


--
-- Name: acc_expense; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_expense (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    account_id uuid NOT NULL,
    description text NOT NULL,
    amount bigint NOT NULL,
    evidence text NOT NULL,
    invoice_format text,
    invoice_no text,
    seller_tax_id text,
    paid text NOT NULL,
    pay_from text,
    bank_account_id uuid,
    supplier_id uuid,
    deduction_code text DEFAULT '1'::text NOT NULL,
    invoice_date date,
    bank_line_id uuid,
    import_row_id uuid,
    amount_includes_tax boolean DEFAULT false NOT NULL,
    CONSTRAINT acc_expense_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_expense_check CHECK (((evidence = 'invoice'::text) = (invoice_format IS NOT NULL))),
    CONSTRAINT acc_expense_check1 CHECK (((evidence = 'invoice'::text) OR ((deduction_code = '1'::text) AND (invoice_date IS NULL)))),
    CONSTRAINT acc_expense_check2 CHECK (((evidence = 'invoice'::text) = ((invoice_no IS NOT NULL) AND (seller_tax_id IS NOT NULL)))),
    CONSTRAINT acc_expense_check3 CHECK (((paid = 'paid'::text) = (pay_from IS NOT NULL))),
    CONSTRAINT acc_expense_check4 CHECK (((NOT (pay_from IS DISTINCT FROM 'bank'::text)) = (bank_account_id IS NOT NULL))),
    CONSTRAINT acc_expense_check5 CHECK (((paid = 'unpaid'::text) OR (supplier_id IS NULL))),
    CONSTRAINT acc_expense_deduction_code_check CHECK ((deduction_code = ANY (ARRAY['1'::text, '3'::text]))),
    CONSTRAINT acc_expense_description_check CHECK ((description <> ''::text)),
    CONSTRAINT acc_expense_evidence_check CHECK ((evidence = ANY (ARRAY['invoice'::text, 'receipt'::text]))),
    CONSTRAINT acc_expense_invoice_format_check CHECK ((invoice_format = ANY (ARRAY['e_invoice'::text, 'triplicate'::text, 'computer'::text, 'cash_register_triplicate'::text, 'cash_register_duplicate'::text, 'other_with_tax'::text]))),
    CONSTRAINT acc_expense_paid_check CHECK ((paid = ANY (ARRAY['paid'::text, 'unpaid'::text]))),
    CONSTRAINT acc_expense_pay_from_check CHECK ((pay_from = ANY (ARRAY['bank'::text, 'cash'::text]))),
    CONSTRAINT acc_expense_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_expense_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN workspace_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN doc_no SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN doc_date SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN status SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN row_version SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN notes SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN source_kind SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN source_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN created_by SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN created_at SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN updated_at SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN posted_by SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN posted_at SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN voided_by SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN voided_at SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN void_reason SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN seq SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN account_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN description SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN amount SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN evidence SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN invoice_format SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN invoice_no SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN seller_tax_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN paid SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN pay_from SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN bank_account_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN supplier_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN deduction_code SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN invoice_date SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN bank_line_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN import_row_id SET (pg_attver=152203787136);
ALTER TABLE ONLY public.acc_expense ALTER COLUMN amount_includes_tax SET (pg_attver=152205075352);


--
-- Name: acc_expense_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_expense_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_expense_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_expense_seq_seq OWNED BY public.acc_expense.seq;


--
-- Name: acc_fee_input_pending; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_fee_input_pending (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    voucher_id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    vat_period text NOT NULL,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    input_doc_id uuid,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_fee_input_pending_vat_period_check CHECK ((vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN company_id SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN id SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN voucher_id SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN channel_account_id SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN vat_period SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN net SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN tax SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN input_doc_id SET (pg_attver=152204625968);
ALTER TABLE ONLY public.acc_fee_input_pending ALTER COLUMN created_at SET (pg_attver=152204625968);


--
-- Name: acc_input_doc; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_input_doc (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    seller_tax_id text NOT NULL,
    doc_date date NOT NULL,
    format_code text NOT NULL,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    deduction_code text DEFAULT '1'::text NOT NULL,
    vat_period text NOT NULL,
    source_kind text NOT NULL,
    source_id uuid,
    source_doc_no text,
    original_doc_id uuid,
    status text DEFAULT 'active'::text NOT NULL,
    void_reason text,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    amount_includes_tax boolean DEFAULT false NOT NULL,
    CONSTRAINT acc_input_doc_check CHECK (((format_code = ANY (ARRAY['23'::text, '24'::text])) = (original_doc_id IS NOT NULL))),
    CONSTRAINT acc_input_doc_check1 CHECK (((source_kind = 'manual'::text) = (source_id IS NULL))),
    CONSTRAINT acc_input_doc_deduction_code_check CHECK ((deduction_code = ANY (ARRAY['1'::text, '2'::text, '3'::text, '4'::text]))),
    CONSTRAINT acc_input_doc_doc_no_check CHECK ((doc_no <> ''::text)),
    CONSTRAINT acc_input_doc_format_code_check CHECK ((format_code = ANY (ARRAY['21'::text, '22'::text, '23'::text, '24'::text, '25'::text]))),
    CONSTRAINT acc_input_doc_net_check CHECK ((net >= 0)),
    CONSTRAINT acc_input_doc_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_input_doc_seller_tax_id_check CHECK ((seller_tax_id ~ '^[0-9]{8}$'::text)),
    CONSTRAINT acc_input_doc_status_check CHECK ((status = ANY (ARRAY['active'::text, 'voided'::text]))),
    CONSTRAINT acc_input_doc_tax_check CHECK ((tax >= 0)),
    CONSTRAINT acc_input_doc_tax_included_22 CHECK (((NOT amount_includes_tax) OR (format_code = '22'::text))),
    CONSTRAINT acc_input_doc_vat_period_check CHECK ((vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN company_id SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN id SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN doc_no SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN seller_tax_id SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN doc_date SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN format_code SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN net SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN tax SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN deduction_code SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN vat_period SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN source_kind SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN source_id SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN source_doc_no SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN original_doc_id SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN status SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN void_reason SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN row_version SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN created_at SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN updated_at SET (pg_attver=152203895104);
ALTER TABLE ONLY public.acc_input_doc ALTER COLUMN amount_includes_tax SET (pg_attver=152205069400);


--
-- Name: acc_input_doc_source; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_input_doc_source (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    input_doc_id uuid NOT NULL,
    source_kind text NOT NULL,
    source_id uuid NOT NULL,
    source_doc_no text,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_input_doc_source_net_check CHECK ((net >= 0)),
    CONSTRAINT acc_input_doc_source_status_check CHECK ((status = ANY (ARRAY['active'::text, 'voided'::text]))),
    CONSTRAINT acc_input_doc_source_tax_check CHECK ((tax >= 0))
);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN company_id SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN id SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN input_doc_id SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN source_kind SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN source_id SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN source_doc_no SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN net SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN tax SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN status SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN created_at SET (pg_attver=152203966872);
ALTER TABLE ONLY public.acc_input_doc_source ALTER COLUMN updated_at SET (pg_attver=152203966872);


--
-- Name: acc_input_import_row; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_input_import_row (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    batch_id uuid NOT NULL,
    vat_period text NOT NULL,
    seller_tax_id text NOT NULL,
    seller_name text,
    invoice_no text NOT NULL,
    invoice_date date NOT NULL,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    format_code text,
    buyer_tax_id text,
    status text NOT NULL,
    input_doc_id uuid,
    reject_reason text,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_input_import_row_check CHECK (((status = 'rejected'::text) = (reject_reason IS NOT NULL))),
    CONSTRAINT acc_input_import_row_invoice_no_check CHECK ((invoice_no <> ''::text)),
    CONSTRAINT acc_input_import_row_net_check CHECK ((net >= 0)),
    CONSTRAINT acc_input_import_row_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_input_import_row_seller_tax_id_check CHECK ((seller_tax_id ~ '^[0-9]{8}$'::text)),
    CONSTRAINT acc_input_import_row_status_check CHECK ((status = ANY (ARRAY['matched'::text, 'amount_mismatch'::text, 'not_in_books'::text, 'rejected'::text, 'linked'::text]))),
    CONSTRAINT acc_input_import_row_tax_check CHECK ((tax >= 0)),
    CONSTRAINT acc_input_import_row_vat_period_check CHECK ((vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN company_id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN batch_id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN vat_period SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN seller_tax_id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN seller_name SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN invoice_no SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN invoice_date SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN net SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN tax SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN format_code SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN buyer_tax_id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN status SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN input_doc_id SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN reject_reason SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN row_version SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN created_at SET (pg_attver=152204737872);
ALTER TABLE ONLY public.acc_input_import_row ALTER COLUMN updated_at SET (pg_attver=152204737872);


--
-- Name: acc_item_match; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_item_match (
    id bigint NOT NULL,
    company_id uuid NOT NULL,
    debit_item_id uuid NOT NULL,
    credit_item_id uuid NOT NULL,
    amount bigint NOT NULL,
    source_kind text NOT NULL,
    source_id text NOT NULL,
    matched_on date NOT NULL,
    period text NOT NULL,
    voided_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_item_match_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_item_match_period_check CHECK ((period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'::text)),
    CONSTRAINT acc_item_match_source_id_check CHECK ((source_id <> ''::text)),
    CONSTRAINT acc_item_match_source_kind_check CHECK ((source_kind <> ''::text))
);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN id SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN company_id SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN debit_item_id SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN credit_item_id SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN amount SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN source_kind SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN source_id SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN matched_on SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN period SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN voided_at SET (pg_attver=152203128320);
ALTER TABLE ONLY public.acc_item_match ALTER COLUMN created_at SET (pg_attver=152203128320);


--
-- Name: acc_item_match_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.acc_item_match ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.acc_item_match_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: acc_open_item; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_open_item (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    account_id uuid NOT NULL,
    side text NOT NULL,
    dc text NOT NULL,
    party_kind text,
    party_id uuid,
    origin_voucher_line_id uuid,
    doc_kind text,
    doc_id uuid,
    doc_no text,
    invoice_no text,
    channel_order_no text,
    doc_date date NOT NULL,
    due_date date,
    amount bigint NOT NULL,
    settled_amount bigint DEFAULT 0 NOT NULL,
    original_amount bigint NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    note text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_open_item_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_open_item_check CHECK (((settled_amount >= 0) AND (settled_amount <= amount))),
    CONSTRAINT acc_open_item_check1 CHECK (((status = 'settled'::text) = (settled_amount = amount))),
    CONSTRAINT acc_open_item_check2 CHECK (((party_kind IS NULL) = (party_id IS NULL))),
    CONSTRAINT acc_open_item_dc_check CHECK ((dc = ANY (ARRAY['debit'::text, 'credit'::text]))),
    CONSTRAINT acc_open_item_original_amount_check CHECK ((original_amount > 0)),
    CONSTRAINT acc_open_item_party_kind_check CHECK ((party_kind = ANY (ARRAY['customer'::text, 'supplier'::text, 'channel'::text]))),
    CONSTRAINT acc_open_item_side_check CHECK ((side = ANY (ARRAY['receivable'::text, 'payable'::text]))),
    CONSTRAINT acc_open_item_status_check CHECK ((status = ANY (ARRAY['open'::text, 'settled'::text])))
);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN company_id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN account_id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN side SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN dc SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN party_kind SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN party_id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN origin_voucher_line_id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN doc_kind SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN doc_id SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN doc_no SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN invoice_no SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN channel_order_no SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN doc_date SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN due_date SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN amount SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN settled_amount SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN original_amount SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN status SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN note SET (pg_attver=152203051216);
ALTER TABLE ONLY public.acc_open_item ALTER COLUMN created_at SET (pg_attver=152203051216);


--
-- Name: acc_opening_draft; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_opening_draft (
    company_id uuid NOT NULL,
    lines jsonb DEFAULT '[]'::jsonb NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_opening_draft_lines_check CHECK ((jsonb_typeof(lines) = 'array'::text)),
    CONSTRAINT acc_opening_draft_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.acc_opening_draft ALTER COLUMN company_id SET (pg_attver=152203218192);
ALTER TABLE ONLY public.acc_opening_draft ALTER COLUMN lines SET (pg_attver=152203218192);
ALTER TABLE ONLY public.acc_opening_draft ALTER COLUMN row_version SET (pg_attver=152203218192);
ALTER TABLE ONLY public.acc_opening_draft ALTER COLUMN updated_at SET (pg_attver=152203218192);


--
-- Name: acc_payment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payment (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    party_kind text,
    party_id uuid,
    method text NOT NULL,
    bank_account_id uuid,
    check_no text,
    check_due_date date,
    amount bigint NOT NULL,
    fee bigint DEFAULT 0 NOT NULL,
    bank_line_id uuid,
    CONSTRAINT acc_payment_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_payment_check CHECK (((party_kind IS NULL) = (party_id IS NULL))),
    CONSTRAINT acc_payment_check1 CHECK (((method = 'bank'::text) = (bank_account_id IS NOT NULL))),
    CONSTRAINT acc_payment_check2 CHECK (((method = 'check'::text) = ((check_no IS NOT NULL) AND (check_due_date IS NOT NULL)))),
    CONSTRAINT acc_payment_fee_check CHECK ((fee >= 0)),
    CONSTRAINT acc_payment_method_check CHECK ((method = ANY (ARRAY['bank'::text, 'cash'::text, 'check'::text]))),
    CONSTRAINT acc_payment_party_kind_check CHECK ((party_kind = 'supplier'::text)),
    CONSTRAINT acc_payment_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_payment_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN workspace_id SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN id SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN doc_no SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN doc_date SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN status SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN row_version SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN notes SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN source_kind SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN source_id SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN created_by SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN created_at SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN updated_at SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN posted_by SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN posted_at SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN voided_by SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN voided_at SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN void_reason SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN seq SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN party_kind SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN party_id SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN method SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN bank_account_id SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN check_no SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN check_due_date SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN amount SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN fee SET (pg_attver=152203454888);
ALTER TABLE ONLY public.acc_payment ALTER COLUMN bank_line_id SET (pg_attver=152203454888);


--
-- Name: acc_payment_alloc; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payment_alloc (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    open_item_id uuid NOT NULL,
    amount bigint NOT NULL,
    CONSTRAINT acc_payment_alloc_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_payment_alloc_line_no_check CHECK ((line_no >= 1))
);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN workspace_id SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN id SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN doc_id SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN line_no SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN source_line_id SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN open_item_id SET (pg_attver=152203521944);
ALTER TABLE ONLY public.acc_payment_alloc ALTER COLUMN amount SET (pg_attver=152203521944);


--
-- Name: acc_payment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_payment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_payment_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_payment_seq_seq OWNED BY public.acc_payment.seq;


--
-- Name: acc_payout_bank_clear; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payout_bank_clear (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    statement_id uuid NOT NULL,
    bank_line_id uuid NOT NULL,
    voucher_id uuid NOT NULL,
    created_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN company_id SET (pg_attver=152204536600);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN id SET (pg_attver=152204536600);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN statement_id SET (pg_attver=152204536600);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN bank_line_id SET (pg_attver=152204536600);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN voucher_id SET (pg_attver=152204536600);
ALTER TABLE ONLY public.acc_payout_bank_clear ALTER COLUMN created_at SET (pg_attver=152204536600);


--
-- Name: acc_payout_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payout_line (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    statement_id uuid NOT NULL,
    line_seq integer NOT NULL,
    line_kind text NOT NULL,
    channel_order_no text,
    gross bigint NOT NULL,
    fees jsonb DEFAULT '[]'::jsonb NOT NULL,
    net bigint NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT acc_payout_line_line_kind_check CHECK ((line_kind = ANY (ARRAY['order'::text, 'refund'::text, 'adjustment'::text]))),
    CONSTRAINT acc_payout_line_line_seq_check CHECK ((line_seq >= 1))
);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN company_id SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN id SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN statement_id SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN line_seq SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN line_kind SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN channel_order_no SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN gross SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN fees SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN net SET (pg_attver=152204435536);
ALTER TABLE ONLY public.acc_payout_line ALTER COLUMN detail SET (pg_attver=152204435536);


--
-- Name: acc_payout_match; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payout_match (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    statement_id uuid NOT NULL,
    voucher_id uuid,
    resolutions jsonb DEFAULT '[]'::jsonb NOT NULL,
    lines jsonb DEFAULT '[]'::jsonb NOT NULL,
    confirmed_by uuid,
    confirmed_at timestamp with time zone NOT NULL,
    reversed_at timestamp with time zone,
    reversal_voucher_id uuid
);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN company_id SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN id SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN statement_id SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN voucher_id SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN resolutions SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN lines SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN confirmed_by SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN confirmed_at SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN reversed_at SET (pg_attver=152204492320);
ALTER TABLE ONLY public.acc_payout_match ALTER COLUMN reversal_voucher_id SET (pg_attver=152204492320);


--
-- Name: acc_payout_statement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_payout_statement (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    seq bigint NOT NULL,
    channel_account_id uuid NOT NULL,
    kind text NOT NULL,
    statement_key text NOT NULL,
    version integer NOT NULL,
    supersedes_id uuid,
    period_from date NOT NULL,
    period_to date NOT NULL,
    payout_date date,
    net_amount bigint NOT NULL,
    invoice_split jsonb DEFAULT '[]'::jsonb NOT NULL,
    source text NOT NULL,
    source_ref text,
    schema integer NOT NULL,
    content_hash text NOT NULL,
    mismatched_lines jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT acc_payout_statement_check CHECK ((period_to >= period_from)),
    CONSTRAINT acc_payout_statement_content_hash_check CHECK ((content_hash ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT acc_payout_statement_kind_check CHECK ((kind = ANY (ARRAY['payout'::text, 'monthly_settlement'::text]))),
    CONSTRAINT acc_payout_statement_schema_check CHECK ((schema = 1)),
    CONSTRAINT acc_payout_statement_source_check CHECK ((source = ANY (ARRAY['file'::text, 'api'::text]))),
    CONSTRAINT acc_payout_statement_statement_key_check CHECK (((char_length(statement_key) >= 1) AND (char_length(statement_key) <= 200))),
    CONSTRAINT acc_payout_statement_version_check CHECK ((version >= 1))
);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN company_id SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN id SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN seq SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN channel_account_id SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN kind SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN statement_key SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN version SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN supersedes_id SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN period_from SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN period_to SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN payout_date SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN net_amount SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN invoice_split SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN source SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN source_ref SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN schema SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN content_hash SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN mismatched_lines SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN created_by SET (pg_attver=152204355280);
ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN created_at SET (pg_attver=152204355280);


--
-- Name: acc_payout_statement_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_payout_statement_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_payout_statement_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_payout_statement_seq_seq OWNED BY public.acc_payout_statement.seq;


--
-- Name: acc_period; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_period (
    company_id uuid NOT NULL,
    period text NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    locked_at timestamp with time zone,
    locked_by uuid,
    locked_by_label text,
    locked_by_role text,
    reopen_count integer DEFAULT 0 NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    close_note text,
    CONSTRAINT acc_period_check CHECK (((status = 'open'::text) OR ((locked_at IS NOT NULL) AND (locked_by_label IS NOT NULL)))),
    CONSTRAINT acc_period_period_check CHECK ((period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'::text)),
    CONSTRAINT acc_period_reopen_count_check CHECK ((reopen_count >= 0)),
    CONSTRAINT acc_period_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_period_status_check CHECK ((status = ANY (ARRAY['open'::text, 'locked'::text])))
);
ALTER TABLE ONLY public.acc_period ALTER COLUMN company_id SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN period SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN status SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN locked_at SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN locked_by SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN locked_by_label SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN locked_by_role SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN reopen_count SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN row_version SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN updated_at SET (pg_attver=152202806464);
ALTER TABLE ONLY public.acc_period ALTER COLUMN close_note SET (pg_attver=152204097208);


--
-- Name: acc_posting_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_posting_log (
    company_id uuid NOT NULL,
    event_id bigint NOT NULL,
    seq bigint NOT NULL,
    event_type text NOT NULL,
    status text NOT NULL,
    voucher_id uuid,
    code text,
    message text,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_posting_log_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT acc_posting_log_check CHECK (((status <> 'posted'::text) OR (voucher_id IS NOT NULL))),
    CONSTRAINT acc_posting_log_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_posting_log_status_check CHECK ((status = ANY (ARRAY['posted'::text, 'skipped'::text, 'failed'::text, 'handled'::text])))
);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN company_id SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN event_id SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN seq SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN event_type SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN status SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN voucher_id SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN code SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN message SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN detail SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN attempts SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN row_version SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN created_at SET (pg_attver=152203259744);
ALTER TABLE ONLY public.acc_posting_log ALTER COLUMN updated_at SET (pg_attver=152203259744);


--
-- Name: acc_question; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_question (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    owner_kind text NOT NULL,
    owner_id uuid NOT NULL,
    parent_id uuid,
    text text NOT NULL,
    by_account_id uuid,
    firm_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_question_check CHECK (((parent_id IS NULL) OR (parent_id <> id))),
    CONSTRAINT acc_question_owner_kind_check CHECK ((owner_kind = ANY (ARRAY['voucher'::text, 'expense'::text, 'bank_line'::text]))),
    CONSTRAINT acc_question_text_check CHECK (((char_length(text) >= 1) AND (char_length(text) <= 500)))
);
ALTER TABLE ONLY public.acc_question ALTER COLUMN company_id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN owner_kind SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN owner_id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN parent_id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN text SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN by_account_id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN firm_id SET (pg_attver=152204852176);
ALTER TABLE ONLY public.acc_question ALTER COLUMN created_at SET (pg_attver=152204852176);


--
-- Name: acc_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_receipt (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    party_kind text NOT NULL,
    party_id uuid NOT NULL,
    method text NOT NULL,
    bank_account_id uuid,
    check_no text,
    check_due_date date,
    amount bigint NOT NULL,
    fee bigint DEFAULT 0 NOT NULL,
    excess_as text DEFAULT 'advance'::text NOT NULL,
    bank_line_id uuid,
    CONSTRAINT acc_receipt_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_receipt_check CHECK (((method = 'bank'::text) = (bank_account_id IS NOT NULL))),
    CONSTRAINT acc_receipt_check1 CHECK (((method = 'check'::text) = ((check_no IS NOT NULL) AND (check_due_date IS NOT NULL)))),
    CONSTRAINT acc_receipt_excess_as_check CHECK ((excess_as = ANY (ARRAY['advance'::text, 'bad_debt_recovery'::text]))),
    CONSTRAINT acc_receipt_fee_check CHECK ((fee >= 0)),
    CONSTRAINT acc_receipt_method_check CHECK ((method = ANY (ARRAY['bank'::text, 'cash'::text, 'check'::text]))),
    CONSTRAINT acc_receipt_party_kind_check CHECK ((party_kind = ANY (ARRAY['customer'::text, 'channel'::text]))),
    CONSTRAINT acc_receipt_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_receipt_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN workspace_id SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN id SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN doc_no SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN doc_date SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN status SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN row_version SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN notes SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN source_kind SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN source_id SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN created_by SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN created_at SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN updated_at SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN posted_by SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN posted_at SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN voided_by SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN voided_at SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN void_reason SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN seq SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN party_kind SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN party_id SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN method SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN bank_account_id SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN check_no SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN check_due_date SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN amount SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN fee SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN excess_as SET (pg_attver=152203341336);
ALTER TABLE ONLY public.acc_receipt ALTER COLUMN bank_line_id SET (pg_attver=152203341336);


--
-- Name: acc_receipt_alloc; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_receipt_alloc (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    open_item_id uuid NOT NULL,
    amount bigint NOT NULL,
    CONSTRAINT acc_receipt_alloc_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_receipt_alloc_line_no_check CHECK ((line_no >= 1))
);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN workspace_id SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN id SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN doc_id SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN line_no SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN source_line_id SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN open_item_id SET (pg_attver=152203413256);
ALTER TABLE ONLY public.acc_receipt_alloc ALTER COLUMN amount SET (pg_attver=152203413256);


--
-- Name: acc_receipt_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_receipt_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_receipt_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_receipt_seq_seq OWNED BY public.acc_receipt.seq;


--
-- Name: acc_recurring; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_recurring (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    name text NOT NULL,
    summary text NOT NULL,
    lines jsonb NOT NULL,
    day_of_month smallint NOT NULL,
    next_run_on date,
    source_voucher_id uuid,
    archived_at timestamp with time zone,
    last_failure text,
    last_failed_at timestamp with time zone,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    CONSTRAINT acc_recurring_day_of_month_check CHECK (((day_of_month >= 1) AND (day_of_month <= 28))),
    CONSTRAINT acc_recurring_last_failure_check CHECK ((char_length(last_failure) <= 300)),
    CONSTRAINT acc_recurring_lines_check CHECK ((jsonb_typeof(lines) = 'array'::text)),
    CONSTRAINT acc_recurring_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 80))),
    CONSTRAINT acc_recurring_summary_check CHECK (((char_length(summary) >= 1) AND (char_length(summary) <= 200)))
);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN company_id SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN id SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN name SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN summary SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN lines SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN day_of_month SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN next_run_on SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN source_voucher_id SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN archived_at SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN last_failure SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN last_failed_at SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN created_by SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN created_at SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN updated_at SET (pg_attver=152204957104);
ALTER TABLE ONLY public.acc_recurring ALTER COLUMN row_version SET (pg_attver=152204957104);


--
-- Name: acc_recurring_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_recurring_run (
    company_id uuid NOT NULL,
    recurring_id uuid NOT NULL,
    yyyymm text NOT NULL,
    voucher_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_recurring_run_yyyymm_check CHECK ((yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.acc_recurring_run ALTER COLUMN company_id SET (pg_attver=152205014056);
ALTER TABLE ONLY public.acc_recurring_run ALTER COLUMN recurring_id SET (pg_attver=152205014056);
ALTER TABLE ONLY public.acc_recurring_run ALTER COLUMN yyyymm SET (pg_attver=152205014056);
ALTER TABLE ONLY public.acc_recurring_run ALTER COLUMN voucher_id SET (pg_attver=152205014056);
ALTER TABLE ONLY public.acc_recurring_run ALTER COLUMN created_at SET (pg_attver=152205014056);


--
-- Name: acc_settlement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_settlement (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    kind text NOT NULL,
    party_kind text NOT NULL,
    party_id uuid NOT NULL,
    difference_reason text,
    reason text,
    attachment_ids jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT acc_settlement_attachment_ids_check CHECK ((jsonb_typeof(attachment_ids) = 'array'::text)),
    CONSTRAINT acc_settlement_check CHECK (((kind <> 'bad_debt'::text) OR (reason IS NOT NULL))),
    CONSTRAINT acc_settlement_difference_reason_check CHECK ((difference_reason = ANY (ARRAY['bank_fee'::text, 'sales_discount'::text, 'rounding'::text, 'bad_debt'::text]))),
    CONSTRAINT acc_settlement_kind_check CHECK ((kind = ANY (ARRAY['offset'::text, 'bad_debt'::text]))),
    CONSTRAINT acc_settlement_party_kind_check CHECK ((party_kind = ANY (ARRAY['customer'::text, 'supplier'::text, 'channel'::text]))),
    CONSTRAINT acc_settlement_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_settlement_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN workspace_id SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN id SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN doc_no SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN doc_date SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN status SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN row_version SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN notes SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN source_kind SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN source_id SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN created_by SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN created_at SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN updated_at SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN posted_by SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN posted_at SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN voided_by SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN voided_at SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN void_reason SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN seq SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN kind SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN party_kind SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN party_id SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN difference_reason SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN reason SET (pg_attver=152203563056);
ALTER TABLE ONLY public.acc_settlement ALTER COLUMN attachment_ids SET (pg_attver=152203563056);


--
-- Name: acc_settlement_item; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_settlement_item (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    open_item_id uuid NOT NULL,
    dc text NOT NULL,
    amount bigint NOT NULL,
    CONSTRAINT acc_settlement_item_amount_check CHECK ((amount > 0)),
    CONSTRAINT acc_settlement_item_dc_check CHECK ((dc = ANY (ARRAY['debit'::text, 'credit'::text]))),
    CONSTRAINT acc_settlement_item_line_no_check CHECK ((line_no >= 1))
);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN workspace_id SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN id SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN doc_id SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN line_no SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN source_line_id SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN open_item_id SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN dc SET (pg_attver=152203626040);
ALTER TABLE ONLY public.acc_settlement_item ALTER COLUMN amount SET (pg_attver=152203626040);


--
-- Name: acc_settlement_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.acc_settlement_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: acc_settlement_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.acc_settlement_seq_seq OWNED BY public.acc_settlement.seq;


--
-- Name: acc_vat_period; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_vat_period (
    company_id uuid NOT NULL,
    period text NOT NULL,
    cycle text NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    carry_forward_in bigint,
    result_json jsonb,
    prepared_at timestamp with time zone,
    prepared_by uuid,
    filed_on date,
    filed_at timestamp with time zone,
    filed_by uuid,
    filing_ref text,
    settlement_voucher_id uuid,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    media_snapshot bytea,
    CONSTRAINT acc_vat_period_carry_forward_in_check CHECK ((carry_forward_in >= 0)),
    CONSTRAINT acc_vat_period_check CHECK (((status = 'open'::text) OR (result_json IS NOT NULL))),
    CONSTRAINT acc_vat_period_check1 CHECK (((status = 'filed'::text) = (filed_at IS NOT NULL))),
    CONSTRAINT acc_vat_period_cycle_check CHECK ((cycle = ANY (ARRAY['bimonthly'::text, 'monthly'::text]))),
    CONSTRAINT acc_vat_period_filing_ref_check CHECK ((char_length(filing_ref) <= 100)),
    CONSTRAINT acc_vat_period_period_check CHECK ((period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'::text)),
    CONSTRAINT acc_vat_period_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_vat_period_status_check CHECK ((status = ANY (ARRAY['open'::text, 'prepared'::text, 'filed'::text])))
);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN company_id SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN period SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN cycle SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN status SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN carry_forward_in SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN result_json SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN prepared_at SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN prepared_by SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN filed_on SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN filed_at SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN filed_by SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN filing_ref SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN settlement_voucher_id SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN row_version SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN created_at SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN updated_at SET (pg_attver=152204688192);
ALTER TABLE ONLY public.acc_vat_period ALTER COLUMN media_snapshot SET (pg_attver=152204839832);


--
-- Name: acc_voucher; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_voucher (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    seq bigint NOT NULL,
    doc_no text,
    voucher_date date NOT NULL,
    period text NOT NULL,
    kind text NOT NULL,
    display_type text NOT NULL,
    status text DEFAULT 'draft'::text NOT NULL,
    review_status text DEFAULT 'pending'::text NOT NULL,
    summary text NOT NULL,
    source_kind text NOT NULL,
    source_id text NOT NULL,
    source_seq integer DEFAULT 1 NOT NULL,
    source_doc_kind text,
    source_doc_id uuid,
    source_doc_no text,
    source_event_type text,
    reverses_voucher_id uuid,
    reversed_by_voucher_id uuid,
    correction_of_voucher_id uuid,
    reason text,
    prepared_by_kind text NOT NULL,
    prepared_by_account_id uuid,
    on_behalf_of_account_id uuid,
    original_actor_account_id uuid,
    posted_by uuid,
    posted_at timestamp with time zone,
    reviewed_by uuid,
    reviewed_at timestamp with time zone,
    reviewer_firm_id uuid,
    voided_by uuid,
    voided_at timestamp with time zone,
    warnings jsonb DEFAULT '[]'::jsonb NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_voucher_check CHECK (((status <> 'posted'::text) OR ((doc_no IS NOT NULL) AND (posted_at IS NOT NULL)))),
    CONSTRAINT acc_voucher_display_type_check CHECK ((display_type = ANY (ARRAY['收入'::text, '支出'::text, '轉帳'::text]))),
    CONSTRAINT acc_voucher_kind_check CHECK ((kind = ANY (ARRAY['auto'::text, 'manual'::text, 'opening'::text, 'reversal'::text, 'closing'::text, 'vat_settlement'::text, 'recurring'::text]))),
    CONSTRAINT acc_voucher_period_check CHECK ((period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'::text)),
    CONSTRAINT acc_voucher_prepared_by_kind_check CHECK ((prepared_by_kind = ANY (ARRAY['account'::text, 'system'::text]))),
    CONSTRAINT acc_voucher_review_status_check CHECK ((review_status = ANY (ARRAY['pending'::text, 'reviewed'::text, 'question'::text]))),
    CONSTRAINT acc_voucher_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT acc_voucher_source_id_check CHECK ((source_id <> ''::text)),
    CONSTRAINT acc_voucher_source_kind_check CHECK ((source_kind <> ''::text)),
    CONSTRAINT acc_voucher_source_seq_check CHECK ((source_seq >= 1)),
    CONSTRAINT acc_voucher_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text]))),
    CONSTRAINT acc_voucher_summary_check CHECK ((summary <> ''::text))
);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN company_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN seq SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN doc_no SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN voucher_date SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN period SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN kind SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN display_type SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN status SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN review_status SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN summary SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_kind SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_seq SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_doc_kind SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_doc_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_doc_no SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN source_event_type SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reverses_voucher_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reversed_by_voucher_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN correction_of_voucher_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reason SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN prepared_by_kind SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN prepared_by_account_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN on_behalf_of_account_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN original_actor_account_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN posted_by SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN posted_at SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reviewed_by SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reviewed_at SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN reviewer_firm_id SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN voided_by SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN voided_at SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN warnings SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN row_version SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN created_at SET (pg_attver=152202850680);
ALTER TABLE ONLY public.acc_voucher ALTER COLUMN updated_at SET (pg_attver=152202850680);


--
-- Name: acc_voucher_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_voucher_line (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    voucher_id uuid NOT NULL,
    seq integer NOT NULL,
    account_id uuid NOT NULL,
    debit bigint DEFAULT 0 NOT NULL,
    credit bigint DEFAULT 0 NOT NULL,
    party_kind text,
    party_id uuid,
    memo text,
    invoice_no text,
    due_date date,
    channel_order_no text,
    open_item_id uuid,
    CONSTRAINT acc_voucher_line_check CHECK (((debit >= 0) AND (credit >= 0) AND ((debit > 0) <> (credit > 0)))),
    CONSTRAINT acc_voucher_line_check1 CHECK (((party_kind IS NULL) = (party_id IS NULL))),
    CONSTRAINT acc_voucher_line_party_kind_check CHECK ((party_kind = ANY (ARRAY['customer'::text, 'supplier'::text, 'channel'::text]))),
    CONSTRAINT acc_voucher_line_seq_check CHECK ((seq >= 1))
);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN company_id SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN id SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN voucher_id SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN seq SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN account_id SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN debit SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN credit SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN party_kind SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN party_id SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN memo SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN invoice_no SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN due_date SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN channel_order_no SET (pg_attver=152202949096);
ALTER TABLE ONLY public.acc_voucher_line ALTER COLUMN open_item_id SET (pg_attver=152202949096);


--
-- Name: acc_voucher_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.acc_voucher ALTER COLUMN seq ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.acc_voucher_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: acc_year; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.acc_year (
    company_id uuid NOT NULL,
    fiscal_year integer NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    closed_at timestamp with time zone,
    closed_by uuid,
    closed_by_label text,
    manifest_sha256 text,
    archive_size bigint,
    reopen_count integer DEFAULT 0 NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT acc_year_archive_size_check CHECK ((archive_size >= 0)),
    CONSTRAINT acc_year_check CHECK (((status = 'closed'::text) = (closed_at IS NOT NULL))),
    CONSTRAINT acc_year_fiscal_year_check CHECK (((fiscal_year >= 1900) AND (fiscal_year <= 9999))),
    CONSTRAINT acc_year_manifest_sha256_check CHECK ((manifest_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT acc_year_reopen_count_check CHECK ((reopen_count >= 0)),
    CONSTRAINT acc_year_status_check CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text])))
);
ALTER TABLE ONLY public.acc_year ALTER COLUMN company_id SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN fiscal_year SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN status SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN closed_at SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN closed_by SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN closed_by_label SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN manifest_sha256 SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN archive_size SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN reopen_count SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN row_version SET (pg_attver=152204911056);
ALTER TABLE ONLY public.acc_year ALTER COLUMN updated_at SET (pg_attver=152204911056);


--
-- Name: account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.account (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    email text NOT NULL,
    email_key text NOT NULL,
    display_name character varying(100) NOT NULL,
    password_hash text NOT NULL,
    totp_secret_enc text,
    totp_enabled boolean DEFAULT false NOT NULL,
    totp_last_step bigint,
    backup_code_hashes text[] DEFAULT '{}'::text[] NOT NULL,
    email_verified_at timestamp with time zone,
    disabled_at timestamp with time zone,
    rate_start timestamp with time zone DEFAULT now() NOT NULL,
    rate_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT account_check CHECK (((NOT totp_enabled) OR (totp_secret_enc IS NOT NULL))),
    CONSTRAINT account_email_check CHECK (((char_length(email) >= 3) AND (char_length(email) <= 254)))
);
ALTER TABLE ONLY public.account ALTER COLUMN id SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN email SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN email_key SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN display_name SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN password_hash SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN totp_secret_enc SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN totp_enabled SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN totp_last_step SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN backup_code_hashes SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN email_verified_at SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN disabled_at SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN rate_start SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN rate_count SET (pg_attver=152198149784);
ALTER TABLE ONLY public.account ALTER COLUMN created_at SET (pg_attver=152198149784);


--
-- Name: adm_attendance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_attendance (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    staff_id uuid NOT NULL,
    unit_id uuid NOT NULL,
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    break_minutes integer NOT NULL,
    note text NOT NULL,
    voided boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN workspace_id SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN id SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN staff_id SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN unit_id SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN start_at SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN end_at SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN break_minutes SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN note SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN voided SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN created_at SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN updated_at SET (pg_attver=152197656008);
ALTER TABLE ONLY public.adm_attendance ALTER COLUMN seq SET (pg_attver=152197656008);


--
-- Name: adm_attendance_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_attendance_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_attendance_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_attendance_seq_seq OWNED BY public.adm_attendance.seq;


--
-- Name: adm_change; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_change (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL,
    record_id uuid NOT NULL,
    at timestamp with time zone NOT NULL,
    reason text NOT NULL,
    before jsonb NOT NULL,
    after jsonb NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_change ALTER COLUMN workspace_id SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN id SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN kind SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN record_id SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN at SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN reason SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN before SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN after SET (pg_attver=152197928336);
ALTER TABLE ONLY public.adm_change ALTER COLUMN seq SET (pg_attver=152197928336);


--
-- Name: adm_change_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_change_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_change_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_change_seq_seq OWNED BY public.adm_change.seq;


--
-- Name: adm_equipment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_equipment (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    code text NOT NULL,
    name text NOT NULL,
    unit_id uuid NOT NULL,
    state text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN workspace_id SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN id SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN code SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN name SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN unit_id SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN state SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN created_at SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN updated_at SET (pg_attver=152197786936);
ALTER TABLE ONLY public.adm_equipment ALTER COLUMN seq SET (pg_attver=152197786936);


--
-- Name: adm_equipment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_equipment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_equipment_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_equipment_seq_seq OWNED BY public.adm_equipment.seq;


--
-- Name: adm_notice; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_notice (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    title text NOT NULL,
    body text NOT NULL,
    unit_id uuid,
    pinned boolean NOT NULL,
    due_at timestamp with time zone,
    archived boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN workspace_id SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN id SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN title SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN body SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN unit_id SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN pinned SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN due_at SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN archived SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN created_at SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN updated_at SET (pg_attver=152197883704);
ALTER TABLE ONLY public.adm_notice ALTER COLUMN seq SET (pg_attver=152197883704);


--
-- Name: adm_notice_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_notice_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_notice_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_notice_seq_seq OWNED BY public.adm_notice.seq;


--
-- Name: adm_request; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_request (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    type text NOT NULL,
    staff_id uuid,
    unit_id uuid NOT NULL,
    title text NOT NULL,
    description text NOT NULL,
    amount_minor bigint NOT NULL,
    currency text DEFAULT 'SIM'::text NOT NULL,
    start_at timestamp with time zone,
    end_at timestamp with time zone,
    status text NOT NULL,
    processing_note text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT adm_request_currency_check CHECK ((currency = 'SIM'::text))
);
ALTER TABLE ONLY public.adm_request ALTER COLUMN workspace_id SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN id SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN type SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN staff_id SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN unit_id SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN title SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN description SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN amount_minor SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN currency SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN start_at SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN end_at SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN status SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN processing_note SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN created_at SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN updated_at SET (pg_attver=152197700472);
ALTER TABLE ONLY public.adm_request ALTER COLUMN seq SET (pg_attver=152197700472);


--
-- Name: adm_request_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_request_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_request_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_request_seq_seq OWNED BY public.adm_request.seq;


--
-- Name: adm_request_transition; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_request_transition (
    workspace_id uuid NOT NULL,
    request_id uuid NOT NULL,
    seq integer NOT NULL,
    status text NOT NULL,
    at timestamp with time zone NOT NULL,
    note text NOT NULL
);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN workspace_id SET (pg_attver=152197752464);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN request_id SET (pg_attver=152197752464);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN seq SET (pg_attver=152197752464);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN status SET (pg_attver=152197752464);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN at SET (pg_attver=152197752464);
ALTER TABLE ONLY public.adm_request_transition ALTER COLUMN note SET (pg_attver=152197752464);


--
-- Name: adm_reservation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_reservation (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    equipment_id uuid NOT NULL,
    staff_id uuid NOT NULL,
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    purpose text NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN workspace_id SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN id SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN equipment_id SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN staff_id SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN start_at SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN end_at SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN purpose SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN status SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN created_at SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN updated_at SET (pg_attver=152197827736);
ALTER TABLE ONLY public.adm_reservation ALTER COLUMN seq SET (pg_attver=152197827736);


--
-- Name: adm_reservation_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_reservation_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_reservation_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_reservation_seq_seq OWNED BY public.adm_reservation.seq;


--
-- Name: adm_shift; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_shift (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    staff_id uuid NOT NULL,
    unit_id uuid NOT NULL,
    start_at timestamp with time zone NOT NULL,
    end_at timestamp with time zone NOT NULL,
    break_minutes integer NOT NULL,
    note text NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN workspace_id SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN id SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN staff_id SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN unit_id SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN start_at SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN end_at SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN break_minutes SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN note SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN status SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN created_at SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN updated_at SET (pg_attver=152197602896);
ALTER TABLE ONLY public.adm_shift ALTER COLUMN seq SET (pg_attver=152197602896);


--
-- Name: adm_shift_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_shift_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_shift_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_shift_seq_seq OWNED BY public.adm_shift.seq;


--
-- Name: adm_staff; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_staff (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    code text NOT NULL,
    alias text NOT NULL,
    unit_id uuid NOT NULL,
    role_label text NOT NULL,
    status text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN workspace_id SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN id SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN code SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN alias SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN unit_id SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN role_label SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN status SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN created_at SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN updated_at SET (pg_attver=152197566952);
ALTER TABLE ONLY public.adm_staff ALTER COLUMN seq SET (pg_attver=152197566952);


--
-- Name: adm_staff_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_staff_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_staff_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_staff_seq_seq OWNED BY public.adm_staff.seq;


--
-- Name: adm_unit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.adm_unit (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    name text NOT NULL,
    kind text NOT NULL,
    parent_id uuid,
    active boolean NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN workspace_id SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN id SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN name SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN kind SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN parent_id SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN active SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN created_at SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN updated_at SET (pg_attver=152197531456);
ALTER TABLE ONLY public.adm_unit ALTER COLUMN seq SET (pg_attver=152197531456);


--
-- Name: adm_unit_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.adm_unit_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: adm_unit_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.adm_unit_seq_seq OWNED BY public.adm_unit.seq;


--
-- Name: api_key; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.api_key (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    public_id character(12) NOT NULL,
    environment text NOT NULL,
    secret_hash bytea NOT NULL,
    last4 character(4) NOT NULL,
    name text NOT NULL,
    scopes text[] DEFAULT '{}'::text[] NOT NULL,
    ip_allowlist cidr[] DEFAULT '{}'::cidr[] NOT NULL,
    return_url_hosts text[] DEFAULT '{}'::text[] NOT NULL,
    channel_account_id uuid,
    expires_at timestamp with time zone,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    last_used_at timestamp with time zone,
    revoked_at timestamp with time zone,
    revoked_by uuid,
    rate_window_start timestamp with time zone,
    rate_count integer DEFAULT 0 NOT NULL,
    CONSTRAINT api_key_environment_check CHECK ((environment = ANY (ARRAY['live'::text, 'test'::text]))),
    CONSTRAINT api_key_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 100))),
    CONSTRAINT api_key_public_id_check CHECK ((public_id ~ '^[0-9A-Za-z]{12}$'::text)),
    CONSTRAINT api_key_rate_count_check CHECK ((rate_count >= 0)),
    CONSTRAINT api_key_secret_hash_check CHECK ((octet_length(secret_hash) = 32))
);
ALTER TABLE ONLY public.api_key ALTER COLUMN workspace_id SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN id SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN public_id SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN environment SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN secret_hash SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN last4 SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN name SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN scopes SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN ip_allowlist SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN return_url_hosts SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN channel_account_id SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN expires_at SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN created_by SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN created_at SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN last_used_at SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN revoked_at SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN revoked_by SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN rate_window_start SET (pg_attver=152205934872);
ALTER TABLE ONLY public.api_key ALTER COLUMN rate_count SET (pg_attver=152205934872);


--
-- Name: app_instance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.app_instance (
    id smallint NOT NULL,
    mode text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT app_instance_id_check CHECK ((id = 1)),
    CONSTRAINT app_instance_mode_check CHECK ((mode = ANY (ARRAY['simulation'::text, 'production'::text])))
);
ALTER TABLE ONLY public.app_instance ALTER COLUMN id SET (pg_attver=152198121496);
ALTER TABLE ONLY public.app_instance ALTER COLUMN mode SET (pg_attver=152198121496);
ALTER TABLE ONLY public.app_instance ALTER COLUMN created_at SET (pg_attver=152198121496);


--
-- Name: audit_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_log (
    id bigint NOT NULL,
    company_id uuid,
    account_id uuid,
    firm_id uuid,
    event text NOT NULL,
    target_kind text,
    target_id text,
    changes jsonb,
    ip text,
    user_agent text,
    at timestamp with time zone NOT NULL,
    actor_kind text DEFAULT 'account'::text NOT NULL,
    on_behalf_of_account_id uuid,
    api_key_id uuid
);
ALTER TABLE ONLY public.audit_log ALTER COLUMN id SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN company_id SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN account_id SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN firm_id SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN event SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN target_kind SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN target_id SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN changes SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN ip SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN user_agent SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN at SET (pg_attver=152198531056);
ALTER TABLE ONLY public.audit_log ALTER COLUMN actor_kind SET (pg_attver=152199230784);
ALTER TABLE ONLY public.audit_log ALTER COLUMN on_behalf_of_account_id SET (pg_attver=152199233688);
ALTER TABLE ONLY public.audit_log ALTER COLUMN api_key_id SET (pg_attver=152206027600);


--
-- Name: audit_log_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: audit_log_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audit_log_id_seq OWNED BY public.audit_log.id;


--
-- Name: auth_session; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.auth_session (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    token_hash character(64) NOT NULL,
    account_id uuid NOT NULL,
    csrf character(64) NOT NULL,
    active_company_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    ip text,
    user_agent character varying(300),
    reauth_failures integer DEFAULT 0 NOT NULL
);
ALTER TABLE ONLY public.auth_session ALTER COLUMN id SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN token_hash SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN account_id SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN csrf SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN active_company_id SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN created_at SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN last_seen_at SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN expires_at SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN ip SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN user_agent SET (pg_attver=152198196688);
ALTER TABLE ONLY public.auth_session ALTER COLUMN reauth_failures SET (pg_attver=152198196688);


--
-- Name: auth_token; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.auth_token (
    token_hash character(64) NOT NULL,
    purpose text NOT NULL,
    account_id uuid,
    email text,
    password_hash text,
    display_name character varying(100),
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT auth_token_check CHECK (((account_id IS NOT NULL) OR (email IS NOT NULL))),
    CONSTRAINT auth_token_purpose_check CHECK ((purpose = ANY (ARRAY['verify_email'::text, 'reset_password'::text, 'invite'::text])))
);
ALTER TABLE ONLY public.auth_token ALTER COLUMN token_hash SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN purpose SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN account_id SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN email SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN password_hash SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN display_name SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN expires_at SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN used_at SET (pg_attver=152198236080);
ALTER TABLE ONLY public.auth_token ALTER COLUMN created_at SET (pg_attver=152198236080);


--
-- Name: bg_job; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bg_job (
    id bigint NOT NULL,
    kind text NOT NULL,
    company_id uuid,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    dedup_key text,
    run_after timestamp with time zone NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    max_attempts integer NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    locked_by text,
    locked_until timestamp with time zone,
    last_error text,
    created_at timestamp with time zone NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT bg_job_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT bg_job_last_error_check CHECK ((char_length(last_error) <= 512)),
    CONSTRAINT bg_job_max_attempts_check CHECK ((max_attempts >= 1)),
    CONSTRAINT bg_job_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'done'::text, 'failed'::text, 'dead'::text])))
);
ALTER TABLE ONLY public.bg_job ALTER COLUMN id SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN kind SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN company_id SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN payload SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN dedup_key SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN run_after SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN attempts SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN max_attempts SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN status SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN locked_by SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN locked_until SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN last_error SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN created_at SET (pg_attver=152199166648);
ALTER TABLE ONLY public.bg_job ALTER COLUMN finished_at SET (pg_attver=152199166648);


--
-- Name: bg_job_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bg_job_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bg_job_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bg_job_id_seq OWNED BY public.bg_job.id;


--
-- Name: bg_worker_heartbeat; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bg_worker_heartbeat (
    worker_id text NOT NULL,
    beat_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.bg_worker_heartbeat ALTER COLUMN worker_id SET (pg_attver=152199216648);
ALTER TABLE ONLY public.bg_worker_heartbeat ALTER COLUMN beat_at SET (pg_attver=152199216648);


--
-- Name: bom; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bom (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    product_id uuid NOT NULL,
    revision bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.bom ALTER COLUMN workspace_id SET (pg_attver=152197428960);
ALTER TABLE ONLY public.bom ALTER COLUMN id SET (pg_attver=152197428960);
ALTER TABLE ONLY public.bom ALTER COLUMN product_id SET (pg_attver=152197428960);
ALTER TABLE ONLY public.bom ALTER COLUMN revision SET (pg_attver=152197428960);
ALTER TABLE ONLY public.bom ALTER COLUMN created_at SET (pg_attver=152197428960);
ALTER TABLE ONLY public.bom ALTER COLUMN seq SET (pg_attver=152197428960);


--
-- Name: bom_component; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bom_component (
    workspace_id uuid NOT NULL,
    bom_id uuid NOT NULL,
    idx smallint NOT NULL,
    product_id uuid NOT NULL,
    quantity bigint NOT NULL
);
ALTER TABLE ONLY public.bom_component ALTER COLUMN workspace_id SET (pg_attver=152197445992);
ALTER TABLE ONLY public.bom_component ALTER COLUMN bom_id SET (pg_attver=152197445992);
ALTER TABLE ONLY public.bom_component ALTER COLUMN idx SET (pg_attver=152197445992);
ALTER TABLE ONLY public.bom_component ALTER COLUMN product_id SET (pg_attver=152197445992);
ALTER TABLE ONLY public.bom_component ALTER COLUMN quantity SET (pg_attver=152197445992);


--
-- Name: bom_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bom_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bom_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bom_seq_seq OWNED BY public.bom.seq;


--
-- Name: channel_connection; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_connection (
    workspace_id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    connection text DEFAULT 'file'::text NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    authorized_until timestamp with time zone,
    last_synced_at timestamp with time zone,
    last_import_at timestamp with time zone,
    last_push_at timestamp with time zone,
    backoff_until timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    poll_failures integer DEFAULT 0 NOT NULL,
    ingest_failures integer DEFAULT 0 NOT NULL,
    last_failed_order text,
    last_failed_code text,
    CONSTRAINT channel_connection_connection_check CHECK ((connection = ANY (ARRAY['file'::text, 'api'::text]))),
    CONSTRAINT channel_connection_ingest_failures_check CHECK ((ingest_failures >= 0)),
    CONSTRAINT channel_connection_last_failed_code_check CHECK ((char_length(last_failed_code) <= 64)),
    CONSTRAINT channel_connection_last_failed_order_check CHECK ((char_length(last_failed_order) <= 100)),
    CONSTRAINT channel_connection_poll_failures_check CHECK ((poll_failures >= 0)),
    CONSTRAINT channel_connection_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT channel_connection_status_check CHECK ((status = ANY (ARRAY['active'::text, 'paused'::text, 'disconnected'::text])))
);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN workspace_id SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN channel_account_id SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN connection SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN status SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN authorized_until SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN last_synced_at SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN last_import_at SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN last_push_at SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN backoff_until SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN row_version SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN updated_at SET (pg_attver=152206135808);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN poll_failures SET (pg_attver=152207105160);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN ingest_failures SET (pg_attver=152207107560);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN last_failed_order SET (pg_attver=152207109640);
ALTER TABLE ONLY public.channel_connection ALTER COLUMN last_failed_code SET (pg_attver=152207110640);


--
-- Name: channel_import_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_import_order (
    batch_id uuid NOT NULL,
    seq integer NOT NULL,
    row_no integer NOT NULL,
    external_order_id text NOT NULL,
    unified jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    outcome text,
    error text,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT channel_import_order_external_order_id_check CHECK (((char_length(external_order_id) >= 1) AND (char_length(external_order_id) <= 100))),
    CONSTRAINT channel_import_order_row_no_check CHECK ((row_no >= 1)),
    CONSTRAINT channel_import_order_seq_check CHECK ((seq >= 1)),
    CONSTRAINT channel_import_order_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'done'::text, 'failed'::text])))
);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN batch_id SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN seq SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN row_no SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN external_order_id SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN unified SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN status SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN outcome SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN error SET (pg_attver=152206551688);
ALTER TABLE ONLY public.channel_import_order ALTER COLUMN updated_at SET (pg_attver=152206551688);


--
-- Name: channel_import_progress; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_import_progress (
    batch_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    total integer NOT NULL,
    done integer DEFAULT 0 NOT NULL,
    failed integer DEFAULT 0 NOT NULL,
    status text DEFAULT 'queued'::text NOT NULL,
    uploaded_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT channel_import_progress_check CHECK (((done + failed) <= total)),
    CONSTRAINT channel_import_progress_done_check CHECK ((done >= 0)),
    CONSTRAINT channel_import_progress_failed_check CHECK ((failed >= 0)),
    CONSTRAINT channel_import_progress_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'running'::text, 'done'::text]))),
    CONSTRAINT channel_import_progress_total_check CHECK ((total >= 0))
);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN batch_id SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN workspace_id SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN channel_account_id SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN total SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN done SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN failed SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN status SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN uploaded_by SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN created_at SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN updated_at SET (pg_attver=152206492368);
ALTER TABLE ONLY public.channel_import_progress ALTER COLUMN finished_at SET (pg_attver=152206492368);


--
-- Name: channel_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    external_order_id text NOT NULL,
    status text NOT NULL,
    status_raw text,
    observed_at timestamp with time zone NOT NULL,
    raw_digest text NOT NULL,
    unified jsonb NOT NULL,
    money_digest text NOT NULL,
    sales_order_id uuid,
    accepted_money_digest text,
    attention text,
    attention_params jsonb DEFAULT '{}'::jsonb NOT NULL,
    public_version integer DEFAULT 0 NOT NULL,
    pii_masked_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT channel_order_external_order_id_check CHECK (((char_length(external_order_id) >= 1) AND (char_length(external_order_id) <= 100))),
    CONSTRAINT channel_order_public_version_check CHECK ((public_version >= 0)),
    CONSTRAINT channel_order_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT channel_order_status_check CHECK ((status = ANY (ARRAY['pending_payment'::text, 'awaiting_shipment'::text, 'shipped'::text, 'delivered'::text, 'completed'::text, 'cancelled'::text, 'return_requested'::text, 'unknown'::text])))
);
ALTER TABLE ONLY public.channel_order ALTER COLUMN workspace_id SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN id SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN channel_account_id SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN external_order_id SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN status SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN status_raw SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN observed_at SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN raw_digest SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN unified SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN money_digest SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN sales_order_id SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN accepted_money_digest SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN attention SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN attention_params SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN public_version SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN pii_masked_at SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN row_version SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN created_at SET (pg_attver=152206177320);
ALTER TABLE ONLY public.channel_order ALTER COLUMN updated_at SET (pg_attver=152206177320);


--
-- Name: channel_order_revision; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_order_revision (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    channel_order_id uuid NOT NULL,
    at timestamp with time zone NOT NULL,
    origin text NOT NULL,
    raw_digest text NOT NULL,
    status_before text,
    status_after text NOT NULL,
    unified jsonb NOT NULL,
    note text,
    CONSTRAINT channel_order_revision_origin_check CHECK ((origin = ANY (ARRAY['file'::text, 'api'::text, 'push'::text, 'open_api'::text])))
);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN id SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN workspace_id SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN channel_order_id SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN at SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN origin SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN raw_digest SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN status_before SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN status_after SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN unified SET (pg_attver=152206243424);
ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN note SET (pg_attver=152206243424);


--
-- Name: channel_order_revision_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.channel_order_revision_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: channel_order_revision_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.channel_order_revision_id_seq OWNED BY public.channel_order_revision.id;


--
-- Name: channel_pii_cursor; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_pii_cursor (
    singleton boolean DEFAULT true NOT NULL,
    after_updated_at timestamp with time zone NOT NULL,
    after_id uuid NOT NULL,
    CONSTRAINT channel_pii_cursor_singleton_check CHECK (singleton)
);
ALTER TABLE ONLY public.channel_pii_cursor ALTER COLUMN singleton SET (pg_attver=152207157584);
ALTER TABLE ONLY public.channel_pii_cursor ALTER COLUMN after_updated_at SET (pg_attver=152207157584);
ALTER TABLE ONLY public.channel_pii_cursor ALTER COLUMN after_id SET (pg_attver=152207157584);


--
-- Name: channel_rate_bucket; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.channel_rate_bucket (
    channel_account_id uuid NOT NULL,
    tokens numeric NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT channel_rate_bucket_tokens_check CHECK ((tokens >= (0)::numeric))
);
ALTER TABLE ONLY public.channel_rate_bucket ALTER COLUMN channel_account_id SET (pg_attver=152207121960);
ALTER TABLE ONLY public.channel_rate_bucket ALTER COLUMN tokens SET (pg_attver=152207121960);
ALTER TABLE ONLY public.channel_rate_bucket ALTER COLUMN updated_at SET (pg_attver=152207121960);


--
-- Name: consignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.consignment (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    channel_order_id uuid,
    sales_order_id uuid,
    shipment_id uuid,
    logistics_account_id uuid,
    provider text NOT NULL,
    carrier text NOT NULL,
    service text NOT NULL,
    provider_ref text,
    merchant_trade_no text,
    tracking_number text,
    cvs_payment_no text,
    cvs_store jsonb,
    cod_amount integer,
    status text NOT NULL,
    needs_query boolean DEFAULT false NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_error text,
    label_printed_at timestamp with time zone,
    last_polled_at timestamp with time zone,
    closed_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT consignment_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT consignment_carrier_check CHECK (((char_length(carrier) >= 1) AND (char_length(carrier) <= 40))),
    CONSTRAINT consignment_check CHECK (((channel_order_id IS NOT NULL) OR (sales_order_id IS NOT NULL))),
    CONSTRAINT consignment_cod_amount_check CHECK ((cod_amount >= 0)),
    CONSTRAINT consignment_cvs_payment_no_check CHECK (((char_length(cvs_payment_no) >= 1) AND (char_length(cvs_payment_no) <= 50))),
    CONSTRAINT consignment_merchant_trade_no_check CHECK (((char_length(merchant_trade_no) >= 1) AND (char_length(merchant_trade_no) <= 40))),
    CONSTRAINT consignment_provider_check CHECK ((provider = ANY (ARRAY['ecpay'::text, 'tcat'::text, 'hct'::text, 'platform'::text, 'manual'::text]))),
    CONSTRAINT consignment_provider_ref_check CHECK (((char_length(provider_ref) >= 1) AND (char_length(provider_ref) <= 100))),
    CONSTRAINT consignment_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT consignment_service_check CHECK ((service = ANY (ARRAY['home'::text, 'cvs_c2c'::text, 'cvs_b2c'::text]))),
    CONSTRAINT consignment_status_check CHECK ((status = ANY (ARRAY['requested'::text, 'created'::text, 'in_transit'::text, 'arrived_store'::text, 'delivered'::text, 'returning'::text, 'returned'::text, 'failed'::text, 'void'::text]))),
    CONSTRAINT consignment_tracking_number_check CHECK (((char_length(tracking_number) >= 1) AND (char_length(tracking_number) <= 50)))
);
ALTER TABLE ONLY public.consignment ALTER COLUMN workspace_id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN channel_order_id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN sales_order_id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN shipment_id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN logistics_account_id SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN provider SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN carrier SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN service SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN provider_ref SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN merchant_trade_no SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN tracking_number SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN cvs_payment_no SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN cvs_store SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN cod_amount SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN status SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN needs_query SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN attempts SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN last_error SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN label_printed_at SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN last_polled_at SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN closed_at SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN row_version SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN created_at SET (pg_attver=152206674832);
ALTER TABLE ONLY public.consignment ALTER COLUMN updated_at SET (pg_attver=152206674832);


--
-- Name: consignment_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.consignment_event (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    consignment_id uuid NOT NULL,
    provider_status_code text NOT NULL,
    status text,
    occurred_at timestamp with time zone NOT NULL,
    message text,
    source text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT consignment_event_message_check CHECK ((char_length(message) <= 200)),
    CONSTRAINT consignment_event_provider_status_code_check CHECK (((char_length(provider_status_code) >= 1) AND (char_length(provider_status_code) <= 40))),
    CONSTRAINT consignment_event_source_check CHECK ((source = ANY (ARRAY['push'::text, 'poll'::text, 'file'::text, 'manual'::text, 'platform'::text]))),
    CONSTRAINT consignment_event_status_check CHECK ((status = ANY (ARRAY['requested'::text, 'created'::text, 'in_transit'::text, 'arrived_store'::text, 'delivered'::text, 'returning'::text, 'returned'::text, 'failed'::text, 'void'::text])))
);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN id SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN workspace_id SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN consignment_id SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN provider_status_code SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN status SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN occurred_at SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN message SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN source SET (pg_attver=152206786688);
ALTER TABLE ONLY public.consignment_event ALTER COLUMN created_at SET (pg_attver=152206786688);


--
-- Name: consignment_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.consignment_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: consignment_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.consignment_event_id_seq OWNED BY public.consignment_event.id;


--
-- Name: consumed_material_lot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.consumed_material_lot (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    work_order_id uuid NOT NULL,
    product_id uuid NOT NULL,
    quantity bigint NOT NULL,
    cost_minor bigint NOT NULL
);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN id SET (pg_attver=152197496152);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN workspace_id SET (pg_attver=152197496152);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN work_order_id SET (pg_attver=152197496152);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN product_id SET (pg_attver=152197496152);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN quantity SET (pg_attver=152197496152);
ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN cost_minor SET (pg_attver=152197496152);


--
-- Name: consumed_material_lot_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.consumed_material_lot_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: consumed_material_lot_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.consumed_material_lot_id_seq OWNED BY public.consumed_material_lot.id;


--
-- Name: crm_record; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.crm_record (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    collection text NOT NULL,
    name text,
    title text,
    customer_id uuid,
    case_id uuid,
    status text,
    notes text,
    lost_reason text,
    due_at timestamp with time zone,
    email text,
    phone text,
    amount_minor bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    archived_at timestamp with time zone,
    CONSTRAINT crm_record_collection_check CHECK ((collection = ANY (ARRAY['customers'::text, 'contacts'::text, 'deals'::text, 'cases'::text, 'tasks'::text, 'milestones'::text, 'suppliers'::text]))),
    CONSTRAINT crm_record_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.crm_record ALTER COLUMN workspace_id SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN id SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN collection SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN name SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN title SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN customer_id SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN case_id SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN status SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN notes SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN lost_reason SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN due_at SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN email SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN phone SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN amount_minor SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN created_at SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN updated_at SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN seq SET (pg_attver=152197119040);
ALTER TABLE ONLY public.crm_record ALTER COLUMN row_version SET (pg_attver=152198504544);
ALTER TABLE ONLY public.crm_record ALTER COLUMN archived_at SET (pg_attver=152198507176);


--
-- Name: crm_record_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.crm_record_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: crm_record_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.crm_record_seq_seq OWNED BY public.crm_record.seq;


--
-- Name: cst_item_cost; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cst_item_cost (
    workspace_id uuid NOT NULL,
    yyyymm text NOT NULL,
    item_id uuid NOT NULL,
    open_qty numeric(18,4) NOT NULL,
    open_value bigint NOT NULL,
    in_valued_qty numeric(18,4) NOT NULL,
    in_valued_value bigint NOT NULL,
    in_avg_qty numeric(18,4) NOT NULL,
    in_avg_value bigint NOT NULL,
    sources jsonb NOT NULL,
    avg_unit_cost numeric(30,10) NOT NULL,
    out_qty numeric(18,4) NOT NULL,
    out_value bigint NOT NULL,
    end_qty numeric(18,4) NOT NULL,
    end_value bigint NOT NULL
);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN workspace_id SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN yyyymm SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN item_id SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN open_qty SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN open_value SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN in_valued_qty SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN in_valued_value SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN in_avg_qty SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN in_avg_value SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN sources SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN avg_unit_cost SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN out_qty SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN out_value SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN end_qty SET (pg_attver=152201822912);
ALTER TABLE ONLY public.cst_item_cost ALTER COLUMN end_value SET (pg_attver=152201822912);


--
-- Name: cst_period; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cst_period (
    workspace_id uuid NOT NULL,
    yyyymm text NOT NULL,
    status text NOT NULL,
    closed_at timestamp with time zone,
    closed_by uuid,
    close_event_id bigint,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    labor_minor bigint,
    overhead_minor bigint,
    allocation_basis text,
    CONSTRAINT cst_period_allocation_basis_check CHECK ((allocation_basis = ANY (ARRAY['hours'::text, 'material'::text]))),
    CONSTRAINT cst_period_check CHECK (((status = 'closed'::text) = (closed_at IS NOT NULL))),
    CONSTRAINT cst_period_labor_minor_check CHECK ((labor_minor >= 0)),
    CONSTRAINT cst_period_overhead_minor_check CHECK ((overhead_minor >= 0)),
    CONSTRAINT cst_period_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT cst_period_status_check CHECK ((status = ANY (ARRAY['open'::text, 'closed'::text]))),
    CONSTRAINT cst_period_yyyymm_check CHECK ((yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'::text))
);
ALTER TABLE ONLY public.cst_period ALTER COLUMN workspace_id SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN yyyymm SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN status SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN closed_at SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN closed_by SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN close_event_id SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN row_version SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN updated_at SET (pg_attver=152201796248);
ALTER TABLE ONLY public.cst_period ALTER COLUMN labor_minor SET (pg_attver=152202504496);
ALTER TABLE ONLY public.cst_period ALTER COLUMN overhead_minor SET (pg_attver=152202504992);
ALTER TABLE ONLY public.cst_period ALTER COLUMN allocation_basis SET (pg_attver=152202505584);


--
-- Name: cst_wo_cost; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cst_wo_cost (
    workspace_id uuid NOT NULL,
    yyyymm text NOT NULL,
    work_order_id uuid NOT NULL,
    open_material bigint NOT NULL,
    open_labor bigint NOT NULL,
    open_overhead bigint NOT NULL,
    open_subcontract bigint NOT NULL,
    in_material bigint NOT NULL,
    in_labor bigint NOT NULL,
    in_overhead bigint NOT NULL,
    in_subcontract bigint NOT NULL,
    out_material bigint NOT NULL,
    out_labor bigint NOT NULL,
    out_overhead bigint NOT NULL,
    out_subcontract bigint NOT NULL,
    loss_minor bigint NOT NULL,
    end_material bigint NOT NULL,
    end_labor bigint NOT NULL,
    end_overhead bigint NOT NULL,
    end_subcontract bigint NOT NULL,
    fg_qty numeric(18,4) NOT NULL,
    hours numeric(12,2) NOT NULL,
    CONSTRAINT cst_wo_cost_end_labor_check CHECK ((end_labor >= 0)),
    CONSTRAINT cst_wo_cost_end_material_check CHECK ((end_material >= 0)),
    CONSTRAINT cst_wo_cost_end_overhead_check CHECK ((end_overhead >= 0)),
    CONSTRAINT cst_wo_cost_end_subcontract_check CHECK ((end_subcontract >= 0))
);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN workspace_id SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN yyyymm SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN work_order_id SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN open_material SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN open_labor SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN open_overhead SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN open_subcontract SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN in_material SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN in_labor SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN in_overhead SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN in_subcontract SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN out_material SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN out_labor SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN out_overhead SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN out_subcontract SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN loss_minor SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN end_material SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN end_labor SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN end_overhead SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN end_subcontract SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN fg_qty SET (pg_attver=152202513856);
ALTER TABLE ONLY public.cst_wo_cost ALTER COLUMN hours SET (pg_attver=152202513856);


--
-- Name: cvs_map_session; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cvs_map_session (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    token_hash bytea NOT NULL,
    logistics_account_id uuid NOT NULL,
    sub_type text NOT NULL,
    return_url text NOT NULL,
    api_key_id uuid,
    created_by uuid,
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    store jsonb,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT cvs_map_session_check CHECK (((used_at IS NULL) = (store IS NULL))),
    CONSTRAINT cvs_map_session_return_url_check CHECK (((char_length(return_url) >= 1) AND (char_length(return_url) <= 2000))),
    CONSTRAINT cvs_map_session_store_check CHECK (((store IS NULL) OR (jsonb_typeof(store) = 'object'::text))),
    CONSTRAINT cvs_map_session_sub_type_check CHECK (((char_length(sub_type) >= 1) AND (char_length(sub_type) <= 20))),
    CONSTRAINT cvs_map_session_token_hash_check CHECK ((octet_length(token_hash) = 32))
);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN workspace_id SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN id SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN token_hash SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN logistics_account_id SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN sub_type SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN return_url SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN api_key_id SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN created_by SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN expires_at SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN used_at SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN store SET (pg_attver=152207044608);
ALTER TABLE ONLY public.cvs_map_session ALTER COLUMN created_at SET (pg_attver=152207044608);


--
-- Name: deal_followup; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.deal_followup (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    deal_id uuid NOT NULL,
    note text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN workspace_id SET (pg_attver=152197162184);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN id SET (pg_attver=152197162184);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN deal_id SET (pg_attver=152197162184);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN note SET (pg_attver=152197162184);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN created_at SET (pg_attver=152197162184);
ALTER TABLE ONLY public.deal_followup ALTER COLUMN seq SET (pg_attver=152197162184);


--
-- Name: deal_followup_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.deal_followup_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: deal_followup_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.deal_followup_seq_seq OWNED BY public.deal_followup.seq;


--
-- Name: dev_sandbox_cvs_session; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.dev_sandbox_cvs_session (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    token_hash bytea NOT NULL,
    api_key_id uuid NOT NULL,
    sub_type text NOT NULL,
    return_url text NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    store jsonb,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT dev_sandbox_cvs_session_check CHECK (((used_at IS NULL) = (store IS NULL))),
    CONSTRAINT dev_sandbox_cvs_session_return_url_check CHECK (((char_length(return_url) >= 1) AND (char_length(return_url) <= 2000))),
    CONSTRAINT dev_sandbox_cvs_session_store_check CHECK (((store IS NULL) OR (jsonb_typeof(store) = 'object'::text))),
    CONSTRAINT dev_sandbox_cvs_session_sub_type_check CHECK (((char_length(sub_type) >= 1) AND (char_length(sub_type) <= 20))),
    CONSTRAINT dev_sandbox_cvs_session_token_hash_check CHECK ((octet_length(token_hash) = 32))
);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN workspace_id SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN id SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN token_hash SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN api_key_id SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN sub_type SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN return_url SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN expires_at SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN used_at SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN store SET (pg_attver=152206927936);
ALTER TABLE ONLY public.dev_sandbox_cvs_session ALTER COLUMN created_at SET (pg_attver=152206927936);


--
-- Name: dev_sandbox_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.dev_sandbox_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    external_order_id text NOT NULL,
    body jsonb NOT NULL,
    body_digest text NOT NULL,
    status text NOT NULL,
    version integer NOT NULL,
    backorder boolean NOT NULL,
    shortages jsonb DEFAULT '[]'::jsonb NOT NULL,
    carrier text,
    tracking_number text,
    shipped_at timestamp with time zone,
    invoice_no text,
    invoice_issued_at timestamp with time zone,
    returned_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT dev_sandbox_order_body_check CHECK ((jsonb_typeof(body) = 'object'::text)),
    CONSTRAINT dev_sandbox_order_body_digest_check CHECK ((body_digest ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT dev_sandbox_order_carrier_check CHECK (((char_length(carrier) >= 1) AND (char_length(carrier) <= 50))),
    CONSTRAINT dev_sandbox_order_check CHECK ((backorder = (jsonb_array_length(shortages) > 0))),
    CONSTRAINT dev_sandbox_order_check1 CHECK (((tracking_number IS NULL) = (shipped_at IS NULL))),
    CONSTRAINT dev_sandbox_order_check2 CHECK (((tracking_number IS NULL) = (carrier IS NULL))),
    CONSTRAINT dev_sandbox_order_check3 CHECK (((invoice_no IS NULL) = (invoice_issued_at IS NULL))),
    CONSTRAINT dev_sandbox_order_check4 CHECK (((returned_at IS NULL) OR (status = 'shipped'::text))),
    CONSTRAINT dev_sandbox_order_external_order_id_check CHECK (((char_length(external_order_id) >= 1) AND (char_length(external_order_id) <= 64))),
    CONSTRAINT dev_sandbox_order_invoice_no_check CHECK ((invoice_no ~ '^ZZ[0-9]{8}$'::text)),
    CONSTRAINT dev_sandbox_order_shortages_check CHECK ((jsonb_typeof(shortages) = 'array'::text)),
    CONSTRAINT dev_sandbox_order_status_check CHECK ((status = ANY (ARRAY['accepted'::text, 'cancelled'::text, 'shipped'::text, 'delivered'::text]))),
    CONSTRAINT dev_sandbox_order_tracking_number_check CHECK (((char_length(tracking_number) >= 1) AND (char_length(tracking_number) <= 50))),
    CONSTRAINT dev_sandbox_order_version_check CHECK ((version >= 1))
);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN workspace_id SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN id SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN external_order_id SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN body SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN body_digest SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN status SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN version SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN backorder SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN shortages SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN carrier SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN tracking_number SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN shipped_at SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN invoice_no SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN invoice_issued_at SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN returned_at SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN created_at SET (pg_attver=152206853536);
ALTER TABLE ONLY public.dev_sandbox_order ALTER COLUMN updated_at SET (pg_attver=152206853536);


--
-- Name: doc_sequence; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.doc_sequence (
    company_id uuid NOT NULL,
    doc_code text NOT NULL,
    yyyymm character(6) NOT NULL,
    last_no integer NOT NULL,
    CONSTRAINT doc_sequence_last_no_check CHECK ((last_no >= 1))
);
ALTER TABLE ONLY public.doc_sequence ALTER COLUMN company_id SET (pg_attver=152198877880);
ALTER TABLE ONLY public.doc_sequence ALTER COLUMN doc_code SET (pg_attver=152198877880);
ALTER TABLE ONLY public.doc_sequence ALTER COLUMN yyyymm SET (pg_attver=152198877880);
ALTER TABLE ONLY public.doc_sequence ALTER COLUMN last_no SET (pg_attver=152198877880);


--
-- Name: einvoice; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    origin text NOT NULL,
    provider text NOT NULL,
    purpose text DEFAULT 'sale'::text NOT NULL,
    request_id bigint,
    request_kind text,
    source_kind text,
    source_id uuid,
    source_seq integer DEFAULT 0 NOT NULL,
    source_doc_no text,
    channel_account_id uuid,
    channel_order_no text,
    number text,
    random_number text,
    issued_at timestamp with time zone,
    period text,
    kind text NOT NULL,
    exchange_mode text DEFAULT 'storage'::text NOT NULL,
    buyer_tax_id text,
    buyer_name text,
    buyer_email text,
    buyer_address text,
    carrier_type text,
    carrier_id_enc text,
    donate_npoban text,
    print_mark boolean DEFAULT false NOT NULL,
    tax_type text NOT NULL,
    zero_tax_reason text,
    customs_clearance_mark text,
    sales_amount bigint DEFAULT 0 NOT NULL,
    zero_tax_sales_amount bigint DEFAULT 0 NOT NULL,
    free_tax_sales_amount bigint DEFAULT 0 NOT NULL,
    tax_amount bigint DEFAULT 0 NOT NULL,
    total_amount bigint DEFAULT 0 NOT NULL,
    taxable_net bigint DEFAULT 0 NOT NULL,
    taxable_tax bigint DEFAULT 0 NOT NULL,
    remark text,
    external_kind text,
    status text NOT NULL,
    held_reason text,
    store_deadline_at timestamp with time zone,
    void_deadline_at timestamp with time zone,
    stored_at timestamp with time zone,
    needs_query boolean DEFAULT false NOT NULL,
    send_generation integer DEFAULT 0 NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_error_code text,
    last_error_message text,
    reissued_from_id uuid,
    reissued_to_id uuid,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    issue_api text,
    recorded_at timestamp with time zone,
    store_checked_at timestamp with time zone,
    CONSTRAINT einvoice_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT einvoice_buyer_tax_id_check CHECK ((buyer_tax_id ~ '^[0-9]{8}$'::text)),
    CONSTRAINT einvoice_customs_clearance_mark_check CHECK ((customs_clearance_mark = ANY (ARRAY['1'::text, '2'::text]))),
    CONSTRAINT einvoice_exchange_mode_check CHECK ((exchange_mode = ANY (ARRAY['storage'::text, 'exchange'::text]))),
    CONSTRAINT einvoice_external_kind_check CHECK (((external_kind IS NULL) OR (external_kind = ANY (ARRAY['e_invoice'::text, 'triplicate'::text, 'computer'::text, 'cash_register_triplicate'::text, 'cash_register_duplicate'::text])))),
    CONSTRAINT einvoice_external_kind_required CHECK (((origin <> 'external'::text) OR (external_kind IS NOT NULL))),
    CONSTRAINT einvoice_free_tax_sales_amount_check CHECK ((free_tax_sales_amount >= 0)),
    CONSTRAINT einvoice_held_reason_check CHECK ((held_reason = ANY (ARRAY['not_live'::text, 'paused'::text, 'suspended'::text]))),
    CONSTRAINT einvoice_issue_api_check CHECK (((issue_api IS NULL) OR (issue_api <> ''::text))),
    CONSTRAINT einvoice_kind_check CHECK ((kind = ANY (ARRAY['b2c'::text, 'b2b'::text]))),
    CONSTRAINT einvoice_number_check CHECK ((number ~ '^[A-Z]{2}[0-9]{8}$'::text)),
    CONSTRAINT einvoice_number_period CHECK (((number IS NULL) OR (period IS NOT NULL))),
    CONSTRAINT einvoice_origin_check CHECK ((origin = ANY (ARRAY['system'::text, 'external'::text]))),
    CONSTRAINT einvoice_period_check CHECK ((period ~ '^[0-9]{3}(0[2468]|1[02])$'::text)),
    CONSTRAINT einvoice_provider_check CHECK ((provider <> ''::text)),
    CONSTRAINT einvoice_purpose_check CHECK ((purpose = ANY (ARRAY['sale'::text, 'reissue'::text]))),
    CONSTRAINT einvoice_random_number_check CHECK ((random_number ~ '^[0-9]{4}$'::text)),
    CONSTRAINT einvoice_request_kind_check CHECK ((request_kind = ANY (ARRAY['sale'::text, 'deposit'::text, 'platform_periodic'::text]))),
    CONSTRAINT einvoice_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT einvoice_sales_amount_check CHECK ((sales_amount >= 0)),
    CONSTRAINT einvoice_send_generation_check CHECK ((send_generation >= 0)),
    CONSTRAINT einvoice_source_kind_check CHECK ((source_kind <> ''::text)),
    CONSTRAINT einvoice_source_seq_check CHECK ((source_seq >= 0)),
    CONSTRAINT einvoice_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'queued'::text, 'issuing'::text, 'issued'::text, 'stored'::text, 'rejected'::text, 'withdrawn'::text, 'void_pending'::text, 'voided'::text, 'cancel_pending'::text, 'cancelled'::text, 'registered'::text]))),
    CONSTRAINT einvoice_tax_amount_check CHECK ((tax_amount >= 0)),
    CONSTRAINT einvoice_tax_type_check CHECK ((tax_type = ANY (ARRAY['1'::text, '2'::text, '3'::text, '9'::text]))),
    CONSTRAINT einvoice_taxable_net_check CHECK ((taxable_net >= 0)),
    CONSTRAINT einvoice_taxable_tax_check CHECK ((taxable_tax >= 0)),
    CONSTRAINT einvoice_total_amount_check CHECK ((total_amount >= 0)),
    CONSTRAINT einvoice_zero_tax_reason_check CHECK ((zero_tax_reason ~ '^7[1-9]$'::text)),
    CONSTRAINT einvoice_zero_tax_sales_amount_check CHECK ((zero_tax_sales_amount >= 0))
);
ALTER TABLE ONLY public.einvoice ALTER COLUMN id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN company_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN origin SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN provider SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN purpose SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN request_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN request_kind SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN source_kind SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN source_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN source_seq SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN source_doc_no SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN channel_account_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN channel_order_no SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN number SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN random_number SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN issued_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN period SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN kind SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN exchange_mode SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN buyer_tax_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN buyer_name SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN buyer_email SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN buyer_address SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN carrier_type SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN carrier_id_enc SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN donate_npoban SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN print_mark SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN tax_type SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN zero_tax_reason SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN customs_clearance_mark SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN sales_amount SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN zero_tax_sales_amount SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN free_tax_sales_amount SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN tax_amount SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN total_amount SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN taxable_net SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN taxable_tax SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN remark SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN external_kind SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN status SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN held_reason SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN store_deadline_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN void_deadline_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN stored_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN needs_query SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN send_generation SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN attempts SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN last_error_code SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN last_error_message SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN reissued_from_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN reissued_to_id SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN created_by SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN created_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN updated_at SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN row_version SET (pg_attver=152205248088);
ALTER TABLE ONLY public.einvoice ALTER COLUMN issue_api SET (pg_attver=152205896400);
ALTER TABLE ONLY public.einvoice ALTER COLUMN recorded_at SET (pg_attver=152205900480);
ALTER TABLE ONLY public.einvoice ALTER COLUMN store_checked_at SET (pg_attver=152205901520);


--
-- Name: einvoice_allowance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_allowance (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    allowance_number text NOT NULL,
    provider_allowance_no text,
    source_kind text NOT NULL,
    source_id uuid,
    request_id bigint,
    tax_type text NOT NULL,
    amount bigint NOT NULL,
    tax_amount bigint NOT NULL,
    total bigint NOT NULL,
    reason text,
    issued_at timestamp with time zone,
    period text,
    status text NOT NULL,
    store_deadline_at timestamp with time zone,
    needs_query boolean DEFAULT false NOT NULL,
    send_generation integer DEFAULT 0 NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_error_code text,
    last_error_message text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    stored_at timestamp with time zone,
    recorded_at timestamp with time zone,
    store_checked_at timestamp with time zone,
    CONSTRAINT einvoice_allowance_allowance_number_check CHECK ((allowance_number ~ '^[A-Za-z0-9-]{1,16}$'::text)),
    CONSTRAINT einvoice_allowance_amount_check CHECK ((amount >= 0)),
    CONSTRAINT einvoice_allowance_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT einvoice_allowance_period_check CHECK ((period ~ '^[0-9]{3}(0[2468]|1[02])$'::text)),
    CONSTRAINT einvoice_allowance_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT einvoice_allowance_send_generation_check CHECK ((send_generation >= 0)),
    CONSTRAINT einvoice_allowance_source_kind_check CHECK ((source_kind = ANY (ARRAY['sales_return'::text, 'price_adjustment'::text, 'manual'::text]))),
    CONSTRAINT einvoice_allowance_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'issuing'::text, 'issued'::text, 'stored'::text, 'rejected'::text, 'void_pending'::text, 'voided'::text, 'withdrawn'::text]))),
    CONSTRAINT einvoice_allowance_tax_amount_check CHECK ((tax_amount >= 0)),
    CONSTRAINT einvoice_allowance_tax_type_check CHECK ((tax_type = ANY (ARRAY['1'::text, '2'::text, '3'::text, '9'::text]))),
    CONSTRAINT einvoice_allowance_total_check CHECK ((total >= 0))
);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN id SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN company_id SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN invoice_id SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN allowance_number SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN provider_allowance_no SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN source_kind SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN source_id SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN request_id SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN tax_type SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN amount SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN tax_amount SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN total SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN reason SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN issued_at SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN period SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN status SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN store_deadline_at SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN needs_query SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN send_generation SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN attempts SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN last_error_code SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN last_error_message SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN created_at SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN updated_at SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN row_version SET (pg_attver=152205421224);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN stored_at SET (pg_attver=152205899944);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN recorded_at SET (pg_attver=152205901024);
ALTER TABLE ONLY public.einvoice_allowance ALTER COLUMN store_checked_at SET (pg_attver=152205902096);


--
-- Name: einvoice_allowance_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_allowance_line (
    allowance_id uuid NOT NULL,
    seq integer NOT NULL,
    description text NOT NULL,
    qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    amount bigint NOT NULL,
    tax bigint DEFAULT 0 NOT NULL,
    tax_type text NOT NULL,
    CONSTRAINT einvoice_allowance_line_description_check CHECK ((description <> ''::text)),
    CONSTRAINT einvoice_allowance_line_seq_check CHECK ((seq >= 1)),
    CONSTRAINT einvoice_allowance_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['1'::text, '2'::text, '3'::text])))
);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN allowance_id SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN seq SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN description SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN qty SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN unit_price_minor SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN amount SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN tax SET (pg_attver=152205501160);
ALTER TABLE ONLY public.einvoice_allowance_line ALTER COLUMN tax_type SET (pg_attver=152205501160);


--
-- Name: einvoice_channel_mode; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_channel_mode (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    invoice_mode text NOT NULL,
    effective_from timestamp with time zone NOT NULL,
    set_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT einvoice_channel_mode_invoice_mode_check CHECK ((invoice_mode <> ''::text))
);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN id SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN company_id SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN channel_account_id SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN invoice_mode SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN effective_from SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN set_by SET (pg_attver=152205597944);
ALTER TABLE ONLY public.einvoice_channel_mode ALTER COLUMN created_at SET (pg_attver=152205597944);


--
-- Name: einvoice_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_line (
    invoice_id uuid NOT NULL,
    seq integer NOT NULL,
    product_id uuid,
    description text NOT NULL,
    qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    amount bigint NOT NULL,
    tax_type text NOT NULL,
    remark text,
    CONSTRAINT einvoice_line_description_check CHECK ((description <> ''::text)),
    CONSTRAINT einvoice_line_seq_check CHECK ((seq >= 1)),
    CONSTRAINT einvoice_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['1'::text, '2'::text, '3'::text])))
);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN invoice_id SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN seq SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN product_id SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN description SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN qty SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN unit_price_minor SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN amount SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN tax_type SET (pg_attver=152205392016);
ALTER TABLE ONLY public.einvoice_line ALTER COLUMN remark SET (pg_attver=152205392016);


--
-- Name: einvoice_platform_reminder; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_platform_reminder (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    request_id bigint,
    label text NOT NULL,
    amount bigint NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    invoice_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT einvoice_platform_reminder_status_check CHECK ((status = ANY (ARRAY['open'::text, 'registered'::text])))
);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN id SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN company_id SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN request_id SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN label SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN amount SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN status SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN invoice_id SET (pg_attver=152205659544);
ALTER TABLE ONLY public.einvoice_platform_reminder ALTER COLUMN created_at SET (pg_attver=152205659544);


--
-- Name: einvoice_reconcile_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_reconcile_run (
    company_id uuid NOT NULL,
    run_on date NOT NULL,
    ok boolean NOT NULL,
    detail jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.einvoice_reconcile_run ALTER COLUMN company_id SET (pg_attver=152205874528);
ALTER TABLE ONLY public.einvoice_reconcile_run ALTER COLUMN run_on SET (pg_attver=152205874528);
ALTER TABLE ONLY public.einvoice_reconcile_run ALTER COLUMN ok SET (pg_attver=152205874528);
ALTER TABLE ONLY public.einvoice_reconcile_run ALTER COLUMN detail SET (pg_attver=152205874528);
ALTER TABLE ONLY public.einvoice_reconcile_run ALTER COLUMN created_at SET (pg_attver=152205874528);


--
-- Name: einvoice_setting; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_setting (
    company_id uuid NOT NULL,
    provider text DEFAULT 'ecpay'::text NOT NULL,
    status text DEFAULT 'not_configured'::text NOT NULL,
    merchant_id_test text,
    merchant_id_live text,
    credential_test_id uuid,
    credential_live_id uuid,
    seller_name text,
    seller_address text,
    person_in_charge text,
    phone text,
    default_carrier_policy text DEFAULT 'vendor_member_carrier'::text NOT NULL,
    auto_issue boolean DEFAULT true NOT NULL,
    default_zero_tax_reason text,
    default_customs_clearance_mark text,
    wizard_acks jsonb DEFAULT '{}'::jsonb NOT NULL,
    test_ok_at timestamp with time zone,
    live_ok_at timestamp with time zone,
    activated_at timestamp with time zone,
    activated_by uuid,
    suspended_reason text,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT einvoice_setting_default_carrier_policy_check CHECK ((default_carrier_policy = ANY (ARRAY['vendor_member_carrier'::text, 'print'::text]))),
    CONSTRAINT einvoice_setting_default_customs_clearance_mark_check CHECK ((default_customs_clearance_mark = ANY (ARRAY['1'::text, '2'::text]))),
    CONSTRAINT einvoice_setting_default_zero_tax_reason_check CHECK ((default_zero_tax_reason ~ '^7[1-9]$'::text)),
    CONSTRAINT einvoice_setting_provider_check CHECK ((provider <> ''::text)),
    CONSTRAINT einvoice_setting_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT einvoice_setting_status_check CHECK ((status = ANY (ARRAY['not_configured'::text, 'testing'::text, 'live'::text, 'suspended'::text])))
);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN company_id SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN provider SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN status SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN merchant_id_test SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN merchant_id_live SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN credential_test_id SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN credential_live_id SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN seller_name SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN seller_address SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN person_in_charge SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN phone SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN default_carrier_policy SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN auto_issue SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN default_zero_tax_reason SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN default_customs_clearance_mark SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN wizard_acks SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN test_ok_at SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN live_ok_at SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN activated_at SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN activated_by SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN suspended_reason SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN row_version SET (pg_attver=152205158272);
ALTER TABLE ONLY public.einvoice_setting ALTER COLUMN updated_at SET (pg_attver=152205158272);


--
-- Name: einvoice_track; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_track (
    company_id uuid NOT NULL,
    period text NOT NULL,
    track text NOT NULL,
    start_no integer NOT NULL,
    end_no integer NOT NULL,
    invoice_type text DEFAULT '07'::text NOT NULL,
    provider_status text,
    used_count integer DEFAULT 0 NOT NULL,
    synced_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT einvoice_track_check CHECK ((end_no >= start_no)),
    CONSTRAINT einvoice_track_end_no_check CHECK (((end_no >= 0) AND (end_no <= 99999999))),
    CONSTRAINT einvoice_track_period_check CHECK ((period ~ '^[0-9]{3}(0[2468]|1[02])$'::text)),
    CONSTRAINT einvoice_track_start_no_check CHECK (((start_no >= 0) AND (start_no <= 99999999))),
    CONSTRAINT einvoice_track_track_check CHECK ((track ~ '^[A-Z]{2}$'::text)),
    CONSTRAINT einvoice_track_used_count_check CHECK ((used_count >= 0))
);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN company_id SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN period SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN track SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN start_no SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN end_no SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN invoice_type SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN provider_status SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN used_count SET (pg_attver=152205207976);
ALTER TABLE ONLY public.einvoice_track ALTER COLUMN synced_at SET (pg_attver=152205207976);


--
-- Name: einvoice_trial; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_trial (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    kind text NOT NULL,
    number text,
    random_number text,
    issued_at timestamp with time zone,
    status text NOT NULL,
    last_error_message text,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT einvoice_trial_kind_check CHECK ((kind = ANY (ARRAY['b2c'::text, 'b2b'::text]))),
    CONSTRAINT einvoice_trial_status_check CHECK ((status = ANY (ARRAY['issued'::text, 'voided'::text, 'failed'::text])))
);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN id SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN company_id SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN kind SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN number SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN random_number SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN issued_at SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN status SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN last_error_message SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN created_by SET (pg_attver=152205627240);
ALTER TABLE ONLY public.einvoice_trial ALTER COLUMN created_at SET (pg_attver=152205627240);


--
-- Name: einvoice_void; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.einvoice_void (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    invoice_id uuid NOT NULL,
    kind text NOT NULL,
    reason text NOT NULL,
    requested_by uuid,
    request_id bigint,
    corrections jsonb,
    status text NOT NULL,
    store_deadline_at timestamp with time zone,
    needs_query boolean DEFAULT false NOT NULL,
    send_generation integer DEFAULT 0 NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    last_error_code text,
    last_error_message text,
    done_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    CONSTRAINT einvoice_void_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT einvoice_void_kind_check CHECK ((kind = ANY (ARRAY['void'::text, 'cancel'::text]))),
    CONSTRAINT einvoice_void_reason_check CHECK ((btrim(reason) <> ''::text)),
    CONSTRAINT einvoice_void_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT einvoice_void_send_generation_check CHECK ((send_generation >= 0)),
    CONSTRAINT einvoice_void_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'issuing'::text, 'done'::text, 'rejected'::text, 'withdrawn'::text])))
);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN id SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN company_id SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN invoice_id SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN kind SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN reason SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN requested_by SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN request_id SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN corrections SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN status SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN store_deadline_at SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN needs_query SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN send_generation SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN attempts SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN last_error_code SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN last_error_message SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN done_at SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN created_at SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN updated_at SET (pg_attver=152205529936);
ALTER TABLE ONLY public.einvoice_void ALTER COLUMN row_version SET (pg_attver=152205529936);


--
-- Name: engagement; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.engagement (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    company_id uuid NOT NULL,
    firm_id uuid NOT NULL,
    status text NOT NULL,
    initiated_by text NOT NULL,
    invite_id uuid,
    invited_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    activated_at timestamp with time zone,
    ended_at timestamp with time zone,
    CONSTRAINT engagement_check CHECK (((status = 'active'::text) <= (activated_at IS NOT NULL))),
    CONSTRAINT engagement_check1 CHECK (((status = ANY (ARRAY['ended'::text, 'declined'::text])) = (ended_at IS NOT NULL))),
    CONSTRAINT engagement_initiated_by_check CHECK ((initiated_by = ANY (ARRAY['company'::text, 'firm'::text]))),
    CONSTRAINT engagement_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'active'::text, 'ended'::text, 'declined'::text])))
);
ALTER TABLE ONLY public.engagement ALTER COLUMN id SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN company_id SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN firm_id SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN status SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN initiated_by SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN invite_id SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN invited_by SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN created_at SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN activated_at SET (pg_attver=152198732304);
ALTER TABLE ONLY public.engagement ALTER COLUMN ended_at SET (pg_attver=152198732304);


--
-- Name: engagement_assignment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.engagement_assignment (
    engagement_id uuid NOT NULL,
    account_id uuid NOT NULL,
    assigned_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.engagement_assignment ALTER COLUMN engagement_id SET (pg_attver=152198803032);
ALTER TABLE ONLY public.engagement_assignment ALTER COLUMN account_id SET (pg_attver=152198803032);
ALTER TABLE ONLY public.engagement_assignment ALTER COLUMN assigned_at SET (pg_attver=152198803032);


--
-- Name: engagement_invite; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.engagement_invite (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    initiated_by text NOT NULL,
    company_id uuid,
    firm_id uuid,
    invitee_email text NOT NULL,
    invitee_key text NOT NULL,
    invited_by uuid,
    sent_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    CONSTRAINT engagement_invite_check CHECK ((((initiated_by = 'company'::text) AND (company_id IS NOT NULL) AND (firm_id IS NULL)) OR ((initiated_by = 'firm'::text) AND (firm_id IS NOT NULL) AND (company_id IS NULL)))),
    CONSTRAINT engagement_invite_initiated_by_check CHECK ((initiated_by = ANY (ARRAY['company'::text, 'firm'::text])))
);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN id SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN initiated_by SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN company_id SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN firm_id SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN invitee_email SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN invitee_key SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN invited_by SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN sent_at SET (pg_attver=152198681216);
ALTER TABLE ONLY public.engagement_invite ALTER COLUMN revoked_at SET (pg_attver=152198681216);


--
-- Name: erp_company_setting; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.erp_company_setting (
    company_id uuid NOT NULL,
    opening_date date NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT erp_company_setting_opening_date_check CHECK ((EXTRACT(day FROM opening_date) = (1)::numeric)),
    CONSTRAINT erp_company_setting_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.erp_company_setting ALTER COLUMN company_id SET (pg_attver=152198913160);
ALTER TABLE ONLY public.erp_company_setting ALTER COLUMN opening_date SET (pg_attver=152198913160);
ALTER TABLE ONLY public.erp_company_setting ALTER COLUMN row_version SET (pg_attver=152198913160);
ALTER TABLE ONLY public.erp_company_setting ALTER COLUMN updated_at SET (pg_attver=152198913160);


--
-- Name: evt_business_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evt_business_event (
    id bigint NOT NULL,
    company_id uuid NOT NULL,
    seq bigint NOT NULL,
    event_type text NOT NULL,
    occurred_on date NOT NULL,
    doc_kind text,
    doc_id uuid,
    doc_no text,
    reverses_event_id bigint,
    actor_kind text NOT NULL,
    actor_account_id uuid,
    payload jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT evt_business_event_seq_check CHECK ((seq >= 1))
);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN id SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN company_id SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN seq SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN event_type SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN occurred_on SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN doc_kind SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN doc_id SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN doc_no SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN reverses_event_id SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN actor_kind SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN actor_account_id SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN payload SET (pg_attver=152198974264);
ALTER TABLE ONLY public.evt_business_event ALTER COLUMN created_at SET (pg_attver=152198974264);


--
-- Name: evt_business_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evt_business_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evt_business_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evt_business_event_id_seq OWNED BY public.evt_business_event.id;


--
-- Name: evt_company_seq; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evt_company_seq (
    company_id uuid NOT NULL,
    last_seq bigint NOT NULL,
    CONSTRAINT evt_company_seq_last_seq_check CHECK ((last_seq >= 1))
);
ALTER TABLE ONLY public.evt_company_seq ALTER COLUMN company_id SET (pg_attver=152198953744);
ALTER TABLE ONLY public.evt_company_seq ALTER COLUMN last_seq SET (pg_attver=152198953744);


--
-- Name: evt_consumer_cursor; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evt_consumer_cursor (
    consumer text NOT NULL,
    company_id uuid NOT NULL,
    last_seq bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT evt_consumer_cursor_last_seq_check CHECK ((last_seq >= 0))
);
ALTER TABLE ONLY public.evt_consumer_cursor ALTER COLUMN consumer SET (pg_attver=152199029968);
ALTER TABLE ONLY public.evt_consumer_cursor ALTER COLUMN company_id SET (pg_attver=152199029968);
ALTER TABLE ONLY public.evt_consumer_cursor ALTER COLUMN last_seq SET (pg_attver=152199029968);
ALTER TABLE ONLY public.evt_consumer_cursor ALTER COLUMN updated_at SET (pg_attver=152199029968);


--
-- Name: evt_consumer_failure; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evt_consumer_failure (
    id bigint NOT NULL,
    consumer text NOT NULL,
    company_id uuid NOT NULL,
    event_id bigint NOT NULL,
    error text NOT NULL,
    at timestamp with time zone NOT NULL,
    CONSTRAINT evt_consumer_failure_error_check CHECK ((char_length(error) <= 512))
);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN id SET (pg_attver=152199063080);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN consumer SET (pg_attver=152199063080);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN company_id SET (pg_attver=152199063080);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN event_id SET (pg_attver=152199063080);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN error SET (pg_attver=152199063080);
ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN at SET (pg_attver=152199063080);


--
-- Name: evt_consumer_failure_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evt_consumer_failure_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evt_consumer_failure_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evt_consumer_failure_id_seq OWNED BY public.evt_consumer_failure.id;


--
-- Name: evt_invoice_request; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.evt_invoice_request (
    id bigint NOT NULL,
    company_id uuid NOT NULL,
    kind text NOT NULL,
    source_kind text NOT NULL,
    source_id uuid NOT NULL,
    source_doc_no text NOT NULL,
    seq integer NOT NULL,
    original_request_id bigint,
    content jsonb NOT NULL,
    status text NOT NULL,
    invoice_no text,
    invoice_date date,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT evt_invoice_request_kind_check CHECK ((kind = ANY (ARRAY['sale'::text, 'deposit'::text, 'adjustment'::text, 'withdraw'::text, 'platform_periodic'::text]))),
    CONSTRAINT evt_invoice_request_seq_check CHECK ((seq >= 1)),
    CONSTRAINT evt_invoice_request_source_kind_check CHECK ((source_kind = ANY (ARRAY['shipment'::text, 'sales_order'::text, 'sales_return'::text, 'channel_settlement'::text]))),
    CONSTRAINT evt_invoice_request_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'accepted'::text, 'done'::text, 'withdrawn'::text])))
);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN id SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN company_id SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN kind SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN source_kind SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN source_id SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN source_doc_no SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN seq SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN original_request_id SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN content SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN status SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN invoice_no SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN invoice_date SET (pg_attver=152199107896);
ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN created_at SET (pg_attver=152199107896);


--
-- Name: evt_invoice_request_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.evt_invoice_request_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: evt_invoice_request_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.evt_invoice_request_id_seq OWNED BY public.evt_invoice_request.id;


--
-- Name: firm; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    tax_id text,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT firm_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 100))),
    CONSTRAINT firm_tax_id_check CHECK ((tax_id ~ '^[0-9]{8}$'::text))
);
ALTER TABLE ONLY public.firm ALTER COLUMN id SET (pg_attver=152198567784);
ALTER TABLE ONLY public.firm ALTER COLUMN name SET (pg_attver=152198567784);
ALTER TABLE ONLY public.firm ALTER COLUMN tax_id SET (pg_attver=152198567784);
ALTER TABLE ONLY public.firm ALTER COLUMN created_by SET (pg_attver=152198567784);
ALTER TABLE ONLY public.firm ALTER COLUMN created_at SET (pg_attver=152198567784);


--
-- Name: firm_invitation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm_invitation (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    firm_id uuid NOT NULL,
    email text NOT NULL,
    email_key text NOT NULL,
    token_hash character(64) NOT NULL,
    invited_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    accepted_at timestamp with time zone,
    accepted_by uuid,
    revoked_at timestamp with time zone
);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN id SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN firm_id SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN email SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN email_key SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN token_hash SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN invited_by SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN created_at SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN expires_at SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN accepted_at SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN accepted_by SET (pg_attver=152198638512);
ALTER TABLE ONLY public.firm_invitation ALTER COLUMN revoked_at SET (pg_attver=152198638512);


--
-- Name: firm_member; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.firm_member (
    firm_id uuid NOT NULL,
    account_id uuid NOT NULL,
    role text NOT NULL,
    status text NOT NULL,
    joined_at timestamp with time zone NOT NULL,
    removed_at timestamp with time zone,
    CONSTRAINT firm_member_role_check CHECK ((role = ANY (ARRAY['firm_owner'::text, 'firm_staff'::text]))),
    CONSTRAINT firm_member_status_check CHECK ((status = ANY (ARRAY['active'::text, 'removed'::text])))
);
ALTER TABLE ONLY public.firm_member ALTER COLUMN firm_id SET (pg_attver=152198601128);
ALTER TABLE ONLY public.firm_member ALTER COLUMN account_id SET (pg_attver=152198601128);
ALTER TABLE ONLY public.firm_member ALTER COLUMN role SET (pg_attver=152198601128);
ALTER TABLE ONLY public.firm_member ALTER COLUMN status SET (pg_attver=152198601128);
ALTER TABLE ONLY public.firm_member ALTER COLUMN joined_at SET (pg_attver=152198601128);
ALTER TABLE ONLY public.firm_member ALTER COLUMN removed_at SET (pg_attver=152198601128);


--
-- Name: goose_db_version; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.goose_db_version (
    id integer NOT NULL,
    version_id bigint NOT NULL,
    is_applied boolean NOT NULL,
    tstamp timestamp without time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.goose_db_version ALTER COLUMN id SET (pg_attver=152196513072);
ALTER TABLE ONLY public.goose_db_version ALTER COLUMN version_id SET (pg_attver=152196513072);
ALTER TABLE ONLY public.goose_db_version ALTER COLUMN is_applied SET (pg_attver=152196513072);
ALTER TABLE ONLY public.goose_db_version ALTER COLUMN tstamp SET (pg_attver=152196513072);


--
-- Name: goose_db_version_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.goose_db_version ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.goose_db_version_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: guide_state; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.guide_state (
    workspace_id uuid NOT NULL,
    mode text NOT NULL,
    flow text,
    started_version integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT guide_state_mode_check CHECK ((mode = ANY (ARRAY['guided'::text, 'full'::text])))
);
ALTER TABLE ONLY public.guide_state ALTER COLUMN workspace_id SET (pg_attver=152198084728);
ALTER TABLE ONLY public.guide_state ALTER COLUMN mode SET (pg_attver=152198084728);
ALTER TABLE ONLY public.guide_state ALTER COLUMN flow SET (pg_attver=152198084728);
ALTER TABLE ONLY public.guide_state ALTER COLUMN started_version SET (pg_attver=152198084728);
ALTER TABLE ONLY public.guide_state ALTER COLUMN created_at SET (pg_attver=152198084728);
ALTER TABLE ONLY public.guide_state ALTER COLUMN updated_at SET (pg_attver=152198084728);


--
-- Name: history; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.history (
    workspace_id uuid NOT NULL,
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    action text NOT NULL,
    result text,
    version integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint
);
ALTER TABLE ONLY public.history ALTER COLUMN workspace_id SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN id SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN action SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN result SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN version SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN created_at SET (pg_attver=152196693280);
ALTER TABLE ONLY public.history ALTER COLUMN seq SET (pg_attver=152198484520);


--
-- Name: imp_batch; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.imp_batch (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    kind text NOT NULL,
    status text NOT NULL,
    file_name text NOT NULL,
    file_sha256 character(64) NOT NULL,
    file_data bytea,
    encoding text NOT NULL,
    header_row integer NOT NULL,
    headers jsonb NOT NULL,
    mapping jsonb NOT NULL,
    enum_values jsonb NOT NULL,
    params jsonb NOT NULL,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    committed_by uuid,
    committed_at timestamp with time zone,
    commit_result text,
    result jsonb,
    CONSTRAINT imp_batch_encoding_check CHECK ((encoding = ANY (ARRAY['utf-8'::text, 'cp950'::text, 'xlsx'::text]))),
    CONSTRAINT imp_batch_header_row_check CHECK ((header_row >= 0)),
    CONSTRAINT imp_batch_status_check CHECK ((status = ANY (ARRAY['needs_mapping'::text, 'checked'::text, 'committed'::text])))
);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN id SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN company_id SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN kind SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN status SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN file_name SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN file_sha256 SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN file_data SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN encoding SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN header_row SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN headers SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN mapping SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN enum_values SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN params SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN created_by SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN created_at SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN updated_at SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN committed_by SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN committed_at SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN commit_result SET (pg_attver=152199308968);
ALTER TABLE ONLY public.imp_batch ALTER COLUMN result SET (pg_attver=152201777040);


--
-- Name: imp_format; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.imp_format (
    company_id uuid NOT NULL,
    kind text NOT NULL,
    header_hash character(64) NOT NULL,
    header_row integer NOT NULL,
    mapping jsonb NOT NULL,
    enum_values jsonb NOT NULL,
    updated_by uuid,
    updated_at timestamp with time zone NOT NULL,
    CONSTRAINT imp_format_header_row_check CHECK ((header_row >= 0))
);
ALTER TABLE ONLY public.imp_format ALTER COLUMN company_id SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN kind SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN header_hash SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN header_row SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN mapping SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN enum_values SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN updated_by SET (pg_attver=152199279352);
ALTER TABLE ONLY public.imp_format ALTER COLUMN updated_at SET (pg_attver=152199279352);


--
-- Name: imp_row; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.imp_row (
    batch_id uuid NOT NULL,
    row_no integer NOT NULL,
    raw jsonb NOT NULL,
    numeric_cols jsonb DEFAULT '[]'::jsonb NOT NULL,
    "values" jsonb NOT NULL,
    level text,
    code text,
    params jsonb NOT NULL,
    skipped boolean DEFAULT false NOT NULL,
    CONSTRAINT imp_row_level_check CHECK ((level = ANY (ARRAY['ok'::text, 'warning'::text, 'error'::text, 'existing'::text]))),
    CONSTRAINT imp_row_row_no_check CHECK ((row_no >= 1))
);
ALTER TABLE ONLY public.imp_row ALTER COLUMN batch_id SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN row_no SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN raw SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN numeric_cols SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN "values" SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN level SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN code SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN params SET (pg_attver=152199354832);
ALTER TABLE ONLY public.imp_row ALTER COLUMN skipped SET (pg_attver=152199354832);


--
-- Name: inbound_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inbound_event (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    source text NOT NULL,
    dedup_key text NOT NULL,
    received_at timestamp with time zone NOT NULL,
    body jsonb NOT NULL,
    processed_at timestamp with time zone,
    attempts integer DEFAULT 0 NOT NULL,
    error text,
    CONSTRAINT inbound_event_attempts_check CHECK ((attempts >= 0)),
    CONSTRAINT inbound_event_dedup_key_check CHECK (((char_length(dedup_key) >= 1) AND (char_length(dedup_key) <= 200))),
    CONSTRAINT inbound_event_error_check CHECK (((error IS NULL) OR (char_length(error) <= 512))),
    CONSTRAINT inbound_event_source_check CHECK (((char_length(source) >= 1) AND (char_length(source) <= 64)))
);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN id SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN workspace_id SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN source SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN dedup_key SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN received_at SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN body SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN processed_at SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN attempts SET (pg_attver=152206044024);
ALTER TABLE ONLY public.inbound_event ALTER COLUMN error SET (pg_attver=152206044024);


--
-- Name: inbound_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inbound_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inbound_event_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inbound_event_id_seq OWNED BY public.inbound_event.id;


--
-- Name: inbound_rate; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inbound_rate (
    source text NOT NULL,
    route_token text NOT NULL,
    window_start timestamp with time zone NOT NULL,
    count integer NOT NULL,
    CONSTRAINT inbound_rate_count_check CHECK ((count >= 0))
);
ALTER TABLE ONLY public.inbound_rate ALTER COLUMN source SET (pg_attver=152206102344);
ALTER TABLE ONLY public.inbound_rate ALTER COLUMN route_token SET (pg_attver=152206102344);
ALTER TABLE ONLY public.inbound_rate ALTER COLUMN window_start SET (pg_attver=152206102344);
ALTER TABLE ONLY public.inbound_rate ALTER COLUMN count SET (pg_attver=152206102344);


--
-- Name: inbound_reject; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inbound_reject (
    source text NOT NULL,
    day date NOT NULL,
    count integer NOT NULL,
    CONSTRAINT inbound_reject_count_check CHECK ((count >= 0))
);
ALTER TABLE ONLY public.inbound_reject ALTER COLUMN source SET (pg_attver=152206084168);
ALTER TABLE ONLY public.inbound_reject ALTER COLUMN day SET (pg_attver=152206084168);
ALTER TABLE ONLY public.inbound_reject ALTER COLUMN count SET (pg_attver=152206084168);


--
-- Name: integration_credential; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.integration_credential (
    id uuid NOT NULL,
    company_id uuid NOT NULL,
    kind text NOT NULL,
    ref text DEFAULT 'default'::text NOT NULL,
    ciphertext text NOT NULL,
    last4 text,
    key_version integer DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    updated_by uuid,
    CONSTRAINT integration_credential_key_version_check CHECK ((key_version >= 1)),
    CONSTRAINT integration_credential_kind_check CHECK (((char_length(kind) >= 1) AND (char_length(kind) <= 64))),
    CONSTRAINT integration_credential_ref_check CHECK (((char_length(ref) >= 1) AND (char_length(ref) <= 64)))
);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN id SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN company_id SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN kind SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN ref SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN ciphertext SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN last4 SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN key_version SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN updated_at SET (pg_attver=152205108080);
ALTER TABLE ONLY public.integration_credential ALTER COLUMN updated_by SET (pg_attver=152205108080);


--
-- Name: inv_adjust; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_adjust (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    warehouse_id uuid,
    reason text NOT NULL,
    CONSTRAINT inv_adjust_reason_check CHECK ((reason = ANY (ARRAY['scrap'::text, 'sample'::text, 'other'::text]))),
    CONSTRAINT inv_adjust_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT inv_adjust_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN workspace_id SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN id SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN doc_no SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN doc_date SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN status SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN row_version SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN notes SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN source_kind SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN source_id SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN created_by SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN created_at SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN updated_at SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN posted_by SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN posted_at SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN voided_by SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN voided_at SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN void_reason SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN seq SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN warehouse_id SET (pg_attver=152200128464);
ALTER TABLE ONLY public.inv_adjust ALTER COLUMN reason SET (pg_attver=152200128464);


--
-- Name: inv_adjust_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_adjust_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    direction text NOT NULL,
    qty numeric(18,4) NOT NULL,
    lot_id uuid,
    lot_no text,
    expiry_date date,
    CONSTRAINT inv_adjust_line_direction_check CHECK ((direction = ANY (ARRAY['in'::text, 'out'::text]))),
    CONSTRAINT inv_adjust_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT inv_adjust_line_qty_check CHECK ((qty > (0)::numeric))
);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN workspace_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN doc_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN line_no SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN source_line_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN item_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN warehouse_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN direction SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN qty SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN lot_id SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN lot_no SET (pg_attver=152200183048);
ALTER TABLE ONLY public.inv_adjust_line ALTER COLUMN expiry_date SET (pg_attver=152200183048);


--
-- Name: inv_adjust_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_adjust_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_adjust_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_adjust_seq_seq OWNED BY public.inv_adjust.seq;


--
-- Name: inv_balance; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_balance (
    workspace_id uuid NOT NULL,
    item_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    lot_key text DEFAULT ''::text NOT NULL,
    qty numeric(18,4) DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN workspace_id SET (pg_attver=152199577496);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN item_id SET (pg_attver=152199577496);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN warehouse_id SET (pg_attver=152199577496);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN lot_key SET (pg_attver=152199577496);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN qty SET (pg_attver=152199577496);
ALTER TABLE ONLY public.inv_balance ALTER COLUMN updated_at SET (pg_attver=152199577496);


--
-- Name: inv_bundle_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_bundle_line (
    workspace_id uuid NOT NULL,
    bundle_item_id uuid NOT NULL,
    component_item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    seq integer NOT NULL,
    CONSTRAINT inv_bundle_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT inv_bundle_line_seq_check CHECK ((seq >= 1))
);
ALTER TABLE ONLY public.inv_bundle_line ALTER COLUMN workspace_id SET (pg_attver=152199540088);
ALTER TABLE ONLY public.inv_bundle_line ALTER COLUMN bundle_item_id SET (pg_attver=152199540088);
ALTER TABLE ONLY public.inv_bundle_line ALTER COLUMN component_item_id SET (pg_attver=152199540088);
ALTER TABLE ONLY public.inv_bundle_line ALTER COLUMN qty SET (pg_attver=152199540088);
ALTER TABLE ONLY public.inv_bundle_line ALTER COLUMN seq SET (pg_attver=152199540088);


--
-- Name: inv_count; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_count (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    warehouse_id uuid NOT NULL,
    category text,
    snapshot_move_id bigint DEFAULT 0 NOT NULL,
    CONSTRAINT inv_count_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT inv_count_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.inv_count ALTER COLUMN workspace_id SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN id SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN doc_no SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN doc_date SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN status SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN row_version SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN notes SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN source_kind SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN source_id SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN created_by SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN created_at SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN updated_at SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN posted_by SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN posted_at SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN voided_by SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN voided_at SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN void_reason SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN seq SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN warehouse_id SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN category SET (pg_attver=152200247112);
ALTER TABLE ONLY public.inv_count ALTER COLUMN snapshot_move_id SET (pg_attver=152200247112);


--
-- Name: inv_count_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_count_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    lot_id uuid,
    snapshot_qty numeric(18,4) NOT NULL,
    counted_qty numeric(18,4),
    CONSTRAINT inv_count_line_counted_qty_check CHECK ((counted_qty >= (0)::numeric)),
    CONSTRAINT inv_count_line_line_no_check CHECK ((line_no >= 1))
);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN workspace_id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN doc_id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN line_no SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN source_line_id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN item_id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN lot_id SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN snapshot_qty SET (pg_attver=152200301528);
ALTER TABLE ONLY public.inv_count_line ALTER COLUMN counted_qty SET (pg_attver=152200301528);


--
-- Name: inv_count_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_count_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_count_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_count_seq_seq OWNED BY public.inv_count.seq;


--
-- Name: inv_item; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_item (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    code text NOT NULL,
    code_key text NOT NULL,
    barcode text,
    name text NOT NULL,
    spec text,
    category text,
    item_type text NOT NULL,
    replenish text,
    stock_unit text NOT NULL,
    purchase_unit text NOT NULL,
    purchase_factor integer DEFAULT 1 NOT NULL,
    allow_fraction boolean DEFAULT false NOT NULL,
    tax_type text NOT NULL,
    sale_price_minor bigint DEFAULT 0 NOT NULL,
    wholesale_price_minor bigint,
    purchase_price_minor bigint,
    lot_tracked boolean DEFAULT false NOT NULL,
    shelf_life_days integer,
    safety_stock numeric(18,4) DEFAULT 0 NOT NULL,
    reorder_point numeric(18,4) DEFAULT 0 NOT NULL,
    lead_time_days integer DEFAULT 0 NOT NULL,
    min_order_qty numeric(18,4) DEFAULT 0 NOT NULL,
    order_multiple numeric(18,4) DEFAULT 0 NOT NULL,
    default_supplier_id uuid,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT inv_item_item_type_check CHECK ((item_type = ANY (ARRAY['goods'::text, 'material'::text, 'semi'::text, 'finished'::text, 'service'::text, 'bundle'::text]))),
    CONSTRAINT inv_item_lead_time_days_check CHECK ((lead_time_days >= 0)),
    CONSTRAINT inv_item_min_order_qty_check CHECK ((min_order_qty >= (0)::numeric)),
    CONSTRAINT inv_item_order_multiple_check CHECK ((order_multiple >= (0)::numeric)),
    CONSTRAINT inv_item_purchase_factor_check CHECK ((purchase_factor >= 1)),
    CONSTRAINT inv_item_purchase_price_minor_check CHECK ((purchase_price_minor >= 0)),
    CONSTRAINT inv_item_reorder_point_check CHECK ((reorder_point >= (0)::numeric)),
    CONSTRAINT inv_item_replenish_check CHECK ((replenish = ANY (ARRAY['buy'::text, 'make'::text, 'subcontract'::text]))),
    CONSTRAINT inv_item_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT inv_item_safety_stock_check CHECK ((safety_stock >= (0)::numeric)),
    CONSTRAINT inv_item_sale_price_minor_check CHECK ((sale_price_minor >= 0)),
    CONSTRAINT inv_item_shelf_life_days_check CHECK ((shelf_life_days >= 1)),
    CONSTRAINT inv_item_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text]))),
    CONSTRAINT inv_item_wholesale_price_minor_check CHECK ((wholesale_price_minor >= 0))
);
ALTER TABLE ONLY public.inv_item ALTER COLUMN workspace_id SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN id SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN code SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN code_key SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN barcode SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN name SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN spec SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN category SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN item_type SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN replenish SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN stock_unit SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN purchase_unit SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN purchase_factor SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN allow_fraction SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN tax_type SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN sale_price_minor SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN wholesale_price_minor SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN purchase_price_minor SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN lot_tracked SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN shelf_life_days SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN safety_stock SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN reorder_point SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN lead_time_days SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN min_order_qty SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN order_multiple SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN default_supplier_id SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN archived_at SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN row_version SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN created_at SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN updated_at SET (pg_attver=152199453936);
ALTER TABLE ONLY public.inv_item ALTER COLUMN seq SET (pg_attver=152199453936);


--
-- Name: inv_item_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_item_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_item_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_item_seq_seq OWNED BY public.inv_item.seq;


--
-- Name: inv_lot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_lot (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    item_id uuid NOT NULL,
    lot_no text NOT NULL,
    lot_no_key text NOT NULL,
    expiry_date date,
    received_on date NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN workspace_id SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN id SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN item_id SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN lot_no SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN lot_no_key SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN expiry_date SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN received_on SET (pg_attver=152199794392);
ALTER TABLE ONLY public.inv_lot ALTER COLUMN created_at SET (pg_attver=152199794392);


--
-- Name: inv_move; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_move (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    item_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    lot_id uuid,
    qty numeric(18,4) NOT NULL,
    doc_date date NOT NULL,
    doc_kind text NOT NULL,
    doc_id uuid NOT NULL,
    doc_line_id uuid,
    move_kind text NOT NULL,
    reason text,
    bundle_item_id uuid,
    reverses_move_id bigint,
    inflow_value_minor bigint,
    cost_minor bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT inv_move_check CHECK (((move_kind = ANY (ARRAY['adjust_in'::text, 'adjust_out'::text])) = (reason IS NOT NULL))),
    CONSTRAINT inv_move_move_kind_check CHECK ((move_kind = ANY (ARRAY['receipt'::text, 'purchase_return'::text, 'shipment'::text, 'sales_return'::text, 'store_sale'::text, 'store_return'::text, 'transfer_out'::text, 'transfer_in'::text, 'count_gain'::text, 'count_loss'::text, 'adjust_in'::text, 'adjust_out'::text, 'opening'::text, 'issue'::text, 'material_return'::text, 'fg_receipt'::text, 'subcontract_out'::text, 'subcontract_in'::text]))),
    CONSTRAINT inv_move_qty_check CHECK ((qty <> (0)::numeric)),
    CONSTRAINT inv_move_reason_check CHECK ((reason = ANY (ARRAY['scrap'::text, 'sample'::text, 'other'::text])))
);
ALTER TABLE ONLY public.inv_move ALTER COLUMN id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN workspace_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN item_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN warehouse_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN lot_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN qty SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN doc_date SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN doc_kind SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN doc_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN doc_line_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN move_kind SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN reason SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN bundle_item_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN reverses_move_id SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN inflow_value_minor SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN cost_minor SET (pg_attver=152199834096);
ALTER TABLE ONLY public.inv_move ALTER COLUMN created_at SET (pg_attver=152199834096);


--
-- Name: inv_move_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_move_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_move_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_move_id_seq OWNED BY public.inv_move.id;


--
-- Name: inv_opening; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_opening (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    CONSTRAINT inv_opening_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT inv_opening_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN workspace_id SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN id SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN doc_no SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN doc_date SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN status SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN row_version SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN notes SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN source_kind SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN source_id SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN created_by SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN created_at SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN updated_at SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN posted_by SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN posted_at SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN voided_by SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN voided_at SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN void_reason SET (pg_attver=152199928064);
ALTER TABLE ONLY public.inv_opening ALTER COLUMN seq SET (pg_attver=152199928064);


--
-- Name: inv_opening_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_opening_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    unit_cost_minor bigint NOT NULL,
    lot_no text,
    expiry_date date,
    CONSTRAINT inv_opening_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT inv_opening_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT inv_opening_line_unit_cost_minor_check CHECK ((unit_cost_minor >= 0))
);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN workspace_id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN doc_id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN line_no SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN source_line_id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN item_id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN warehouse_id SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN qty SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN unit_cost_minor SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN lot_no SET (pg_attver=152199973696);
ALTER TABLE ONLY public.inv_opening_line ALTER COLUMN expiry_date SET (pg_attver=152199973696);


--
-- Name: inv_opening_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_opening_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_opening_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_opening_seq_seq OWNED BY public.inv_opening.seq;


--
-- Name: inv_transfer; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_transfer (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    from_warehouse_id uuid NOT NULL,
    to_warehouse_id uuid NOT NULL,
    CONSTRAINT inv_transfer_check CHECK ((from_warehouse_id <> to_warehouse_id)),
    CONSTRAINT inv_transfer_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT inv_transfer_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN workspace_id SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN id SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN doc_no SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN doc_date SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN status SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN row_version SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN notes SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN source_kind SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN source_id SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN created_by SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN created_at SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN updated_at SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN posted_by SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN posted_at SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN voided_by SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN voided_at SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN void_reason SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN seq SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN from_warehouse_id SET (pg_attver=152200024200);
ALTER TABLE ONLY public.inv_transfer ALTER COLUMN to_warehouse_id SET (pg_attver=152200024200);


--
-- Name: inv_transfer_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_transfer_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    lot_id uuid,
    CONSTRAINT inv_transfer_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT inv_transfer_line_qty_check CHECK ((qty > (0)::numeric))
);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN workspace_id SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN id SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN doc_id SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN line_no SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN source_line_id SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN item_id SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN qty SET (pg_attver=152200085312);
ALTER TABLE ONLY public.inv_transfer_line ALTER COLUMN lot_id SET (pg_attver=152200085312);


--
-- Name: inv_transfer_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_transfer_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_transfer_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_transfer_seq_seq OWNED BY public.inv_transfer.seq;


--
-- Name: inv_warehouse; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inv_warehouse (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    code text NOT NULL,
    code_key text NOT NULL,
    name text NOT NULL,
    kind text NOT NULL,
    nettable boolean DEFAULT true NOT NULL,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    party_id uuid,
    CONSTRAINT inv_warehouse_kind_check CHECK ((kind = ANY (ARRAY['warehouse'::text, 'store'::text, 'subcontractor'::text]))),
    CONSTRAINT inv_warehouse_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN workspace_id SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN id SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN code SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN code_key SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN name SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN kind SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN nettable SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN archived_at SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN row_version SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN created_at SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN updated_at SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN seq SET (pg_attver=152199408776);
ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN party_id SET (pg_attver=152202496960);


--
-- Name: inv_warehouse_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.inv_warehouse_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: inv_warehouse_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.inv_warehouse_seq_seq OWNED BY public.inv_warehouse.seq;


--
-- Name: invitation; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.invitation (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    company_id uuid NOT NULL,
    email text NOT NULL,
    email_key text NOT NULL,
    roles text[] NOT NULL,
    token_hash character(64) NOT NULL,
    invited_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    accepted_at timestamp with time zone,
    accepted_by uuid,
    revoked_at timestamp with time zone,
    CONSTRAINT invitation_roles_check CHECK ((cardinality(roles) > 0))
);
ALTER TABLE ONLY public.invitation ALTER COLUMN id SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN company_id SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN email SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN email_key SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN roles SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN token_hash SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN invited_by SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN created_at SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN expires_at SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN accepted_at SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN accepted_by SET (pg_attver=152198410512);
ALTER TABLE ONLY public.invitation ALTER COLUMN revoked_at SET (pg_attver=152198410512);


--
-- Name: known_device; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.known_device (
    token_hash character(64) NOT NULL,
    account_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.known_device ALTER COLUMN token_hash SET (pg_attver=152198298168);
ALTER TABLE ONLY public.known_device ALTER COLUMN account_id SET (pg_attver=152198298168);
ALTER TABLE ONLY public.known_device ALTER COLUMN created_at SET (pg_attver=152198298168);
ALTER TABLE ONLY public.known_device ALTER COLUMN expires_at SET (pg_attver=152198298168);


--
-- Name: learning_checkpoint; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.learning_checkpoint (
    workspace_id uuid NOT NULL,
    session_id uuid NOT NULL,
    step_id text NOT NULL,
    action text NOT NULL,
    payload jsonb NOT NULL,
    result text NOT NULL,
    version bigint NOT NULL,
    before jsonb NOT NULL,
    after jsonb NOT NULL
);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN workspace_id SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN session_id SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN step_id SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN action SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN payload SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN result SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN version SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN before SET (pg_attver=152198045368);
ALTER TABLE ONLY public.learning_checkpoint ALTER COLUMN after SET (pg_attver=152198045368);


--
-- Name: learning_session; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.learning_session (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    path text NOT NULL,
    run_id text NOT NULL,
    active boolean DEFAULT false NOT NULL,
    paused boolean DEFAULT false NOT NULL,
    scope text DEFAULT 'lesson'::text NOT NULL,
    compact boolean DEFAULT false NOT NULL,
    quiz_choice smallint,
    selected_step text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.learning_session ALTER COLUMN workspace_id SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN id SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN path SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN run_id SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN active SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN paused SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN scope SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN compact SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN quiz_choice SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN selected_step SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN created_at SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN updated_at SET (pg_attver=152197999112);
ALTER TABLE ONLY public.learning_session ALTER COLUMN seq SET (pg_attver=152197999112);


--
-- Name: learning_session_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.learning_session_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: learning_session_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.learning_session_seq_seq OWNED BY public.learning_session.seq;


--
-- Name: ledger; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ledger (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL,
    reference_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.ledger ALTER COLUMN workspace_id SET (pg_attver=152196787880);
ALTER TABLE ONLY public.ledger ALTER COLUMN id SET (pg_attver=152196787880);
ALTER TABLE ONLY public.ledger ALTER COLUMN kind SET (pg_attver=152196787880);
ALTER TABLE ONLY public.ledger ALTER COLUMN reference_id SET (pg_attver=152196787880);
ALTER TABLE ONLY public.ledger ALTER COLUMN created_at SET (pg_attver=152196787880);
ALTER TABLE ONLY public.ledger ALTER COLUMN seq SET (pg_attver=152196787880);


--
-- Name: ledger_entry; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ledger_entry (
    workspace_id uuid NOT NULL,
    ledger_id uuid NOT NULL,
    idx smallint NOT NULL,
    wallet_id uuid NOT NULL,
    amount_minor bigint NOT NULL
);
ALTER TABLE ONLY public.ledger_entry ALTER COLUMN workspace_id SET (pg_attver=152196819728);
ALTER TABLE ONLY public.ledger_entry ALTER COLUMN ledger_id SET (pg_attver=152196819728);
ALTER TABLE ONLY public.ledger_entry ALTER COLUMN idx SET (pg_attver=152196819728);
ALTER TABLE ONLY public.ledger_entry ALTER COLUMN wallet_id SET (pg_attver=152196819728);
ALTER TABLE ONLY public.ledger_entry ALTER COLUMN amount_minor SET (pg_attver=152196819728);


--
-- Name: ledger_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ledger_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: ledger_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ledger_seq_seq OWNED BY public.ledger.seq;


--
-- Name: login_attempt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.login_attempt (
    key_hash text NOT NULL,
    scope text NOT NULL,
    failures integer DEFAULT 0 NOT NULL,
    last_failure_at timestamp with time zone,
    locked_until timestamp with time zone,
    window_start timestamp with time zone,
    window_count integer DEFAULT 0 NOT NULL,
    prev_window_count integer DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT login_attempt_scope_check CHECK ((scope = ANY (ARRAY['login_pair'::text, 'login_ip'::text, 'login_email'::text, 'auth_ip'::text, 'mail_email'::text, 'invite_sender'::text, 'invite_mail'::text, 'invite_mail_email'::text])))
);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN key_hash SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN scope SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN failures SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN last_failure_at SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN locked_until SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN window_start SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN window_count SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN prev_window_count SET (pg_attver=152198270976);
ALTER TABLE ONLY public.login_attempt ALTER COLUMN updated_at SET (pg_attver=152198270976);


--
-- Name: logistics_account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.logistics_account (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    provider text NOT NULL,
    display_name text NOT NULL,
    merchant_ref text,
    environment text DEFAULT 'live'::text NOT NULL,
    connection text DEFAULT 'file'::text NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    route_token character(32) NOT NULL,
    services text[] DEFAULT '{}'::text[] NOT NULL,
    b2c_verified boolean DEFAULT false NOT NULL,
    sender jsonb DEFAULT '{}'::jsonb NOT NULL,
    seq bigint NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT logistics_account_connection_check CHECK ((connection = ANY (ARRAY['api'::text, 'file'::text]))),
    CONSTRAINT logistics_account_display_name_check CHECK (((char_length(display_name) >= 1) AND (char_length(display_name) <= 100))),
    CONSTRAINT logistics_account_environment_check CHECK ((environment = ANY (ARRAY['test'::text, 'live'::text]))),
    CONSTRAINT logistics_account_merchant_ref_check CHECK (((char_length(merchant_ref) >= 1) AND (char_length(merchant_ref) <= 100))),
    CONSTRAINT logistics_account_provider_check CHECK ((provider = ANY (ARRAY['ecpay'::text, 'tcat'::text, 'hct'::text, 'platform'::text, 'manual'::text]))),
    CONSTRAINT logistics_account_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT logistics_account_services_check CHECK ((services <@ ARRAY['home'::text, 'cvs_c2c'::text, 'cvs_b2c'::text])),
    CONSTRAINT logistics_account_status_check CHECK ((status = ANY (ARRAY['active'::text, 'paused'::text])))
);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN workspace_id SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN id SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN provider SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN display_name SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN merchant_ref SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN environment SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN connection SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN status SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN route_token SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN services SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN b2c_verified SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN sender SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN seq SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN row_version SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN created_at SET (pg_attver=152206607384);
ALTER TABLE ONLY public.logistics_account ALTER COLUMN updated_at SET (pg_attver=152206607384);


--
-- Name: logistics_account_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.logistics_account_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: logistics_account_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.logistics_account_seq_seq OWNED BY public.logistics_account.seq;


--
-- Name: membership; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.membership (
    company_id uuid NOT NULL,
    account_id uuid NOT NULL,
    status text NOT NULL,
    joined_at timestamp with time zone NOT NULL,
    removed_at timestamp with time zone,
    CONSTRAINT membership_status_check CHECK ((status = ANY (ARRAY['active'::text, 'removed'::text])))
);
ALTER TABLE ONLY public.membership ALTER COLUMN company_id SET (pg_attver=152198348664);
ALTER TABLE ONLY public.membership ALTER COLUMN account_id SET (pg_attver=152198348664);
ALTER TABLE ONLY public.membership ALTER COLUMN status SET (pg_attver=152198348664);
ALTER TABLE ONLY public.membership ALTER COLUMN joined_at SET (pg_attver=152198348664);
ALTER TABLE ONLY public.membership ALTER COLUMN removed_at SET (pg_attver=152198348664);


--
-- Name: membership_role; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.membership_role (
    company_id uuid NOT NULL,
    account_id uuid NOT NULL,
    role text NOT NULL,
    CONSTRAINT membership_role_role_check CHECK ((role = ANY (ARRAY['owner'::text, 'accountant'::text, 'sales'::text, 'warehouse'::text, 'bookkeeper'::text])))
);
ALTER TABLE ONLY public.membership_role ALTER COLUMN company_id SET (pg_attver=152198382496);
ALTER TABLE ONLY public.membership_role ALTER COLUMN account_id SET (pg_attver=152198382496);
ALTER TABLE ONLY public.membership_role ALTER COLUMN role SET (pg_attver=152198382496);


--
-- Name: mfg_bom; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_bom (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    item_id uuid NOT NULL,
    version integer NOT NULL,
    base_qty numeric(18,4) NOT NULL,
    status text NOT NULL,
    notes text,
    activated_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT mfg_bom_base_qty_check CHECK ((base_qty > (0)::numeric)),
    CONSTRAINT mfg_bom_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT mfg_bom_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'active'::text, 'inactive'::text]))),
    CONSTRAINT mfg_bom_version_check CHECK ((version >= 1))
);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN workspace_id SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN id SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN item_id SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN version SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN base_qty SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN status SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN notes SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN activated_at SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN row_version SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN created_by SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN created_at SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN updated_at SET (pg_attver=152201865824);
ALTER TABLE ONLY public.mfg_bom ALTER COLUMN seq SET (pg_attver=152201865824);


--
-- Name: mfg_bom_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_bom_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    bom_id uuid NOT NULL,
    line_no integer NOT NULL,
    component_item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    scrap_pct numeric(5,2) DEFAULT 0 NOT NULL,
    backflush boolean DEFAULT true NOT NULL,
    notes text,
    CONSTRAINT mfg_bom_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT mfg_bom_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT mfg_bom_line_scrap_pct_check CHECK (((scrap_pct >= (0)::numeric) AND (scrap_pct < (100)::numeric)))
);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN workspace_id SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN id SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN bom_id SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN line_no SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN component_item_id SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN qty SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN scrap_pct SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN backflush SET (pg_attver=152201912376);
ALTER TABLE ONLY public.mfg_bom_line ALTER COLUMN notes SET (pg_attver=152201912376);


--
-- Name: mfg_bom_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_bom_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_bom_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_bom_seq_seq OWNED BY public.mfg_bom.seq;


--
-- Name: mfg_fg_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_fg_receipt (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    work_order_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    labor_hours numeric(10,2),
    warehouse_id uuid NOT NULL,
    lot_no text,
    expiry_date date,
    lot_id uuid,
    fee_net bigint,
    fee_tax_type text,
    fee_tax bigint,
    fee_total bigint,
    supplier_invoice_no text,
    supplier_invoice_date date,
    CONSTRAINT mfg_fg_receipt_check CHECK (((fee_net IS NULL) = (fee_tax_type IS NULL))),
    CONSTRAINT mfg_fg_receipt_fee_net_check CHECK ((fee_net >= 0)),
    CONSTRAINT mfg_fg_receipt_fee_tax_type_check CHECK ((fee_tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text]))),
    CONSTRAINT mfg_fg_receipt_labor_hours_check CHECK ((labor_hours >= (0)::numeric)),
    CONSTRAINT mfg_fg_receipt_qty_check CHECK ((qty >= (0)::numeric)),
    CONSTRAINT mfg_fg_receipt_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT mfg_fg_receipt_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN workspace_id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN doc_no SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN doc_date SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN status SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN row_version SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN notes SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN source_kind SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN source_id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN created_by SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN created_at SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN updated_at SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN posted_by SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN posted_at SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN voided_by SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN voided_at SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN void_reason SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN seq SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN work_order_id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN qty SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN labor_hours SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN warehouse_id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN lot_no SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN expiry_date SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN lot_id SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN fee_net SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN fee_tax_type SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN fee_tax SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN fee_total SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN supplier_invoice_no SET (pg_attver=152202307888);
ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN supplier_invoice_date SET (pg_attver=152202307888);


--
-- Name: mfg_fg_receipt_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_fg_receipt_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_fg_receipt_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_fg_receipt_seq_seq OWNED BY public.mfg_fg_receipt.seq;


--
-- Name: mfg_issue; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_issue (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    work_order_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    over_issue_reason text,
    CONSTRAINT mfg_issue_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT mfg_issue_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN workspace_id SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN id SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN doc_no SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN doc_date SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN status SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN row_version SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN notes SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN source_kind SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN source_id SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN created_by SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN created_at SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN updated_at SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN posted_by SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN posted_at SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN voided_by SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN voided_at SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN void_reason SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN seq SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN work_order_id SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN warehouse_id SET (pg_attver=152202093640);
ALTER TABLE ONLY public.mfg_issue ALTER COLUMN over_issue_reason SET (pg_attver=152202093640);


--
-- Name: mfg_issue_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_issue_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    wo_material_id uuid NOT NULL,
    item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    lot_id uuid,
    CONSTRAINT mfg_issue_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT mfg_issue_line_qty_check CHECK ((qty > (0)::numeric))
);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN workspace_id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN doc_id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN line_no SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN source_line_id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN wo_material_id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN item_id SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN qty SET (pg_attver=152202141680);
ALTER TABLE ONLY public.mfg_issue_line ALTER COLUMN lot_id SET (pg_attver=152202141680);


--
-- Name: mfg_issue_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_issue_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_issue_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_issue_seq_seq OWNED BY public.mfg_issue.seq;


--
-- Name: mfg_material_return; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_material_return (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    work_order_id uuid NOT NULL,
    warehouse_id uuid NOT NULL,
    CONSTRAINT mfg_material_return_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT mfg_material_return_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN workspace_id SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN id SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN doc_no SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN doc_date SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN status SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN row_version SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN notes SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN source_kind SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN source_id SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN created_by SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN created_at SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN updated_at SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN posted_by SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN posted_at SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN voided_by SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN voided_at SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN void_reason SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN seq SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN work_order_id SET (pg_attver=152202178624);
ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN warehouse_id SET (pg_attver=152202178624);


--
-- Name: mfg_material_return_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_material_return_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    wo_material_id uuid NOT NULL,
    item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    lot_no text,
    lot_id uuid,
    CONSTRAINT mfg_material_return_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT mfg_material_return_line_qty_check CHECK ((qty > (0)::numeric))
);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN workspace_id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN doc_id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN line_no SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN source_line_id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN wo_material_id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN item_id SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN qty SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN lot_no SET (pg_attver=152202226840);
ALTER TABLE ONLY public.mfg_material_return_line ALTER COLUMN lot_id SET (pg_attver=152202226840);


--
-- Name: mfg_material_return_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_material_return_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_material_return_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_material_return_seq_seq OWNED BY public.mfg_material_return.seq;


--
-- Name: mfg_mrp_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_mrp_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    run_id uuid NOT NULL,
    line_no integer NOT NULL,
    kind text NOT NULL,
    item_id uuid NOT NULL,
    supplier_id uuid,
    qty numeric(18,4) NOT NULL,
    due_date date NOT NULL,
    release_date date NOT NULL,
    late boolean DEFAULT false NOT NULL,
    reason text NOT NULL,
    drafts jsonb DEFAULT '[]'::jsonb NOT NULL,
    converted_kind text,
    converted_id uuid,
    converted_doc_no text,
    CONSTRAINT mfg_mrp_line_check CHECK (((converted_kind IS NULL) = (converted_id IS NULL))),
    CONSTRAINT mfg_mrp_line_converted_kind_check CHECK ((converted_kind = ANY (ARRAY['pur_order'::text, 'mfg_work_order'::text]))),
    CONSTRAINT mfg_mrp_line_kind_check CHECK ((kind = ANY (ARRAY['buy'::text, 'make'::text, 'subcontract'::text]))),
    CONSTRAINT mfg_mrp_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT mfg_mrp_line_qty_check CHECK ((qty > (0)::numeric))
);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN workspace_id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN run_id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN line_no SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN kind SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN item_id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN supplier_id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN qty SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN due_date SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN release_date SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN late SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN reason SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN drafts SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN converted_kind SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN converted_id SET (pg_attver=152202431952);
ALTER TABLE ONLY public.mfg_mrp_line ALTER COLUMN converted_doc_no SET (pg_attver=152202431952);


--
-- Name: mfg_mrp_run; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_mrp_run (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    run_at timestamp with time zone NOT NULL,
    run_by uuid,
    as_of_event_seq bigint NOT NULL,
    as_of_fingerprint text NOT NULL,
    today date NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT mfg_mrp_run_as_of_event_seq_check CHECK ((as_of_event_seq >= 0))
);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN workspace_id SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN id SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN run_at SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN run_by SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN as_of_event_seq SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN as_of_fingerprint SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN today SET (pg_attver=152202398712);
ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN seq SET (pg_attver=152202398712);


--
-- Name: mfg_mrp_run_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_mrp_run_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_mrp_run_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_mrp_run_seq_seq OWNED BY public.mfg_mrp_run.seq;


--
-- Name: mfg_wo_material; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_wo_material (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    work_order_id uuid NOT NULL,
    line_no integer NOT NULL,
    item_id uuid NOT NULL,
    line_qty numeric(18,4) NOT NULL,
    base_qty numeric(18,4) NOT NULL,
    scrap_pct numeric(5,2) DEFAULT 0 NOT NULL,
    backflush boolean DEFAULT true NOT NULL,
    required_qty numeric(18,4) NOT NULL,
    issued_qty numeric(18,4) DEFAULT 0 NOT NULL,
    returned_qty numeric(18,4) DEFAULT 0 NOT NULL,
    sent_qty numeric(18,4) DEFAULT 0 NOT NULL,
    notes text,
    CONSTRAINT mfg_wo_material_base_qty_check CHECK ((base_qty > (0)::numeric)),
    CONSTRAINT mfg_wo_material_check CHECK ((returned_qty <= issued_qty)),
    CONSTRAINT mfg_wo_material_issued_qty_check CHECK ((issued_qty >= (0)::numeric)),
    CONSTRAINT mfg_wo_material_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT mfg_wo_material_line_qty_check CHECK ((line_qty > (0)::numeric)),
    CONSTRAINT mfg_wo_material_required_qty_check CHECK ((required_qty >= (0)::numeric)),
    CONSTRAINT mfg_wo_material_returned_qty_check CHECK ((returned_qty >= (0)::numeric)),
    CONSTRAINT mfg_wo_material_scrap_pct_check CHECK (((scrap_pct >= (0)::numeric) AND (scrap_pct < (100)::numeric))),
    CONSTRAINT mfg_wo_material_sent_qty_check CHECK ((sent_qty >= (0)::numeric))
);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN workspace_id SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN id SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN work_order_id SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN line_no SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN item_id SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN line_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN base_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN scrap_pct SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN backflush SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN required_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN issued_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN returned_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN sent_qty SET (pg_attver=152202036392);
ALTER TABLE ONLY public.mfg_wo_material ALTER COLUMN notes SET (pg_attver=152202036392);


--
-- Name: mfg_work_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.mfg_work_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    item_id uuid NOT NULL,
    bom_id uuid,
    planned_qty numeric(18,4) NOT NULL,
    completed_qty numeric(18,4) DEFAULT 0 NOT NULL,
    planned_start date,
    planned_end date,
    issue_warehouse_id uuid NOT NULL,
    fg_warehouse_id uuid NOT NULL,
    subcontract boolean DEFAULT false NOT NULL,
    supplier_id uuid,
    subcontract_unit_price_minor bigint,
    completed_on date,
    closed_on date,
    complete_reason text,
    CONSTRAINT mfg_work_order_check CHECK (((planned_end IS NULL) OR (planned_start IS NULL) OR (planned_end >= planned_start))),
    CONSTRAINT mfg_work_order_check1 CHECK (((NOT subcontract) OR (supplier_id IS NOT NULL))),
    CONSTRAINT mfg_work_order_completed_qty_check CHECK ((completed_qty >= (0)::numeric)),
    CONSTRAINT mfg_work_order_planned_qty_check CHECK ((planned_qty > (0)::numeric)),
    CONSTRAINT mfg_work_order_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT mfg_work_order_source_kind_check CHECK ((source_kind = ANY (ARRAY['manual'::text, 'mfg_mrp_run'::text, 'sal_order'::text]))),
    CONSTRAINT mfg_work_order_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'released'::text, 'in_progress'::text, 'completed'::text, 'closed'::text, 'voided'::text]))),
    CONSTRAINT mfg_work_order_subcontract_unit_price_minor_check CHECK ((subcontract_unit_price_minor >= 0))
);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN workspace_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN doc_no SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN doc_date SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN status SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN row_version SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN notes SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN source_kind SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN source_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN created_by SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN created_at SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN updated_at SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN posted_by SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN posted_at SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN voided_by SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN voided_at SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN void_reason SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN seq SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN item_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN bom_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN planned_qty SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN completed_qty SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN planned_start SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN planned_end SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN issue_warehouse_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN fg_warehouse_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN subcontract SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN supplier_id SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN subcontract_unit_price_minor SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN completed_on SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN closed_on SET (pg_attver=152201963512);
ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN complete_reason SET (pg_attver=152201963512);


--
-- Name: mfg_work_order_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.mfg_work_order_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: mfg_work_order_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.mfg_work_order_seq_seq OWNED BY public.mfg_work_order.seq;


--
-- Name: order_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.order_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    order_id uuid NOT NULL,
    idx smallint NOT NULL,
    product_id uuid NOT NULL,
    name text NOT NULL,
    price_minor bigint NOT NULL,
    cost_minor bigint NOT NULL,
    quantity bigint NOT NULL,
    shipped_quantity bigint DEFAULT 0 NOT NULL,
    returned_quantity bigint DEFAULT 0 NOT NULL
);
ALTER TABLE ONLY public.order_line ALTER COLUMN workspace_id SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN id SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN order_id SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN idx SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN product_id SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN name SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN price_minor SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN cost_minor SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN quantity SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN shipped_quantity SET (pg_attver=152197028896);
ALTER TABLE ONLY public.order_line ALTER COLUMN returned_quantity SET (pg_attver=152197028896);


--
-- Name: outbound_event; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.outbound_event (
    workspace_id uuid NOT NULL,
    id text NOT NULL,
    type text NOT NULL,
    payload jsonb NOT NULL,
    dedup_key text NOT NULL,
    channel_order_ref text,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT outbound_event_dedup_key_check CHECK (((char_length(dedup_key) >= 1) AND (char_length(dedup_key) <= 200))),
    CONSTRAINT outbound_event_id_check CHECK ((id ~ '^evt_[0-9A-HJKMNP-TV-Z]{26}$'::text)),
    CONSTRAINT outbound_event_payload_check CHECK ((jsonb_typeof(payload) = 'object'::text)),
    CONSTRAINT outbound_event_type_check CHECK (((char_length(type) >= 1) AND (char_length(type) <= 50)))
);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN workspace_id SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN id SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN type SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN payload SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN dedup_key SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN channel_order_ref SET (pg_attver=152206359080);
ALTER TABLE ONLY public.outbound_event ALTER COLUMN created_at SET (pg_attver=152206359080);


--
-- Name: party_bank_account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.party_bank_account (
    company_id uuid NOT NULL,
    party_id uuid NOT NULL,
    bank_code character(3) NOT NULL,
    account_no text NOT NULL
);
ALTER TABLE ONLY public.party_bank_account ALTER COLUMN company_id SET (pg_attver=152199670888);
ALTER TABLE ONLY public.party_bank_account ALTER COLUMN party_id SET (pg_attver=152199670888);
ALTER TABLE ONLY public.party_bank_account ALTER COLUMN bank_code SET (pg_attver=152199670888);
ALTER TABLE ONLY public.party_bank_account ALTER COLUMN account_no SET (pg_attver=152199670888);


--
-- Name: party_trade_profile; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.party_trade_profile (
    company_id uuid NOT NULL,
    party_id uuid NOT NULL,
    collection text NOT NULL,
    code text NOT NULL,
    code_key text NOT NULL,
    tax_id text,
    invoice_title text,
    billing_address text,
    shipping_address text,
    payment_terms text DEFAULT 'cash'::text NOT NULL,
    terms_days integer DEFAULT 0 NOT NULL,
    price_includes_tax boolean DEFAULT true NOT NULL,
    default_warehouse_id uuid,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT party_trade_profile_collection_check CHECK ((collection = ANY (ARRAY['customers'::text, 'suppliers'::text]))),
    CONSTRAINT party_trade_profile_payment_terms_check CHECK ((payment_terms = ANY (ARRAY['cash'::text, 'monthly'::text]))),
    CONSTRAINT party_trade_profile_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT party_trade_profile_terms_days_check CHECK (((terms_days >= 0) AND (terms_days <= 180)))
);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN company_id SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN party_id SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN collection SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN code SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN code_key SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN tax_id SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN invoice_title SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN billing_address SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN shipping_address SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN payment_terms SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN terms_days SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN price_includes_tax SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN default_warehouse_id SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN row_version SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN created_at SET (pg_attver=152199620328);
ALTER TABLE ONLY public.party_trade_profile ALTER COLUMN updated_at SET (pg_attver=152199620328);


--
-- Name: product; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.product (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    sku text NOT NULL,
    name text NOT NULL,
    price_minor bigint NOT NULL,
    cost_minor bigint NOT NULL,
    active boolean DEFAULT true NOT NULL,
    on_hand bigint DEFAULT 0 NOT NULL,
    reserved bigint DEFAULT 0 NOT NULL,
    stock_value_minor bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.product ALTER COLUMN workspace_id SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN id SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN sku SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN name SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN price_minor SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN cost_minor SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN active SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN on_hand SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN reserved SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN stock_value_minor SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN created_at SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN updated_at SET (pg_attver=152196854784);
ALTER TABLE ONLY public.product ALTER COLUMN seq SET (pg_attver=152196854784);


--
-- Name: product_lot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.product_lot (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    product_id uuid NOT NULL,
    quantity bigint NOT NULL,
    cost_minor bigint NOT NULL
);
ALTER TABLE ONLY public.product_lot ALTER COLUMN id SET (pg_attver=152196901184);
ALTER TABLE ONLY public.product_lot ALTER COLUMN workspace_id SET (pg_attver=152196901184);
ALTER TABLE ONLY public.product_lot ALTER COLUMN product_id SET (pg_attver=152196901184);
ALTER TABLE ONLY public.product_lot ALTER COLUMN quantity SET (pg_attver=152196901184);
ALTER TABLE ONLY public.product_lot ALTER COLUMN cost_minor SET (pg_attver=152196901184);


--
-- Name: product_lot_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.product_lot_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: product_lot_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.product_lot_id_seq OWNED BY public.product_lot.id;


--
-- Name: product_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.product_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: product_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.product_seq_seq OWNED BY public.product.seq;


--
-- Name: pur_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    supplier_id uuid NOT NULL,
    price_includes_tax boolean NOT NULL,
    order_discount bigint DEFAULT 0 NOT NULL,
    warehouse_id uuid,
    CONSTRAINT pur_order_order_discount_check CHECK ((order_discount >= 0)),
    CONSTRAINT pur_order_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT pur_order_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'confirmed'::text, 'partially_received'::text, 'received'::text, 'closed'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.pur_order ALTER COLUMN workspace_id SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN id SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN doc_no SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN doc_date SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN status SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN row_version SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN notes SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN source_kind SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN source_id SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN created_by SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN created_at SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN updated_at SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN posted_by SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN posted_at SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN voided_by SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN voided_at SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN void_reason SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN seq SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN supplier_id SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN price_includes_tax SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN order_discount SET (pg_attver=152200410048);
ALTER TABLE ONLY public.pur_order ALTER COLUMN warehouse_id SET (pg_attver=152200410048);


--
-- Name: pur_order_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_order_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    description text,
    qty numeric(18,4) NOT NULL,
    unit text NOT NULL,
    stock_qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    tax_type text NOT NULL,
    warehouse_id uuid,
    lot_no text,
    expiry_date date,
    expected_date date,
    received_qty numeric(18,4) DEFAULT 0 NOT NULL,
    CONSTRAINT pur_order_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT pur_order_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT pur_order_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT pur_order_line_stock_qty_check CHECK ((stock_qty > (0)::numeric)),
    CONSTRAINT pur_order_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text]))),
    CONSTRAINT pur_order_line_unit_check CHECK ((unit = ANY (ARRAY['stock'::text, 'purchase'::text]))),
    CONSTRAINT pur_order_line_unit_price_minor_check CHECK ((unit_price_minor >= 0))
);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN workspace_id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN doc_id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN line_no SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN source_line_id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN item_id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN description SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN qty SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN unit SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN stock_qty SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN unit_price_minor SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN discount_pct SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN tax_type SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN warehouse_id SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN lot_no SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN expiry_date SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN expected_date SET (pg_attver=152200469904);
ALTER TABLE ONLY public.pur_order_line ALTER COLUMN received_qty SET (pg_attver=152200469904);


--
-- Name: pur_order_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.pur_order_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: pur_order_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.pur_order_seq_seq OWNED BY public.pur_order.seq;


--
-- Name: pur_receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_receipt (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    supplier_id uuid NOT NULL,
    price_includes_tax boolean NOT NULL,
    order_discount bigint DEFAULT 0 NOT NULL,
    warehouse_id uuid,
    supplier_invoice_no text,
    supplier_invoice_date date,
    CONSTRAINT pur_receipt_order_discount_check CHECK ((order_discount >= 0)),
    CONSTRAINT pur_receipt_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT pur_receipt_source_kind_check CHECK (((source_kind IS NULL) OR (source_kind = 'pur_order'::text))),
    CONSTRAINT pur_receipt_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text]))),
    CONSTRAINT pur_receipt_supplier_invoice_no_check CHECK ((supplier_invoice_no ~ '^[A-Z]{2}[0-9]{8}$'::text))
);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN workspace_id SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN id SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN doc_no SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN doc_date SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN status SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN row_version SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN notes SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN source_kind SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN source_id SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN created_by SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN created_at SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN updated_at SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN posted_by SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN posted_at SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN voided_by SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN voided_at SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN void_reason SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN seq SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN supplier_id SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN price_includes_tax SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN order_discount SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN warehouse_id SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN supplier_invoice_no SET (pg_attver=152200537576);
ALTER TABLE ONLY public.pur_receipt ALTER COLUMN supplier_invoice_date SET (pg_attver=152200537576);


--
-- Name: pur_receipt_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_receipt_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    item_id uuid NOT NULL,
    description text,
    qty numeric(18,4) NOT NULL,
    unit text NOT NULL,
    stock_qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    tax_type text NOT NULL,
    warehouse_id uuid,
    lot_id uuid,
    lot_no text,
    expiry_date date,
    net_minor bigint,
    CONSTRAINT pur_receipt_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT pur_receipt_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT pur_receipt_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT pur_receipt_line_stock_qty_check CHECK ((stock_qty > (0)::numeric)),
    CONSTRAINT pur_receipt_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text]))),
    CONSTRAINT pur_receipt_line_unit_check CHECK ((unit = ANY (ARRAY['stock'::text, 'purchase'::text]))),
    CONSTRAINT pur_receipt_line_unit_price_minor_check CHECK ((unit_price_minor >= 0))
);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN workspace_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN doc_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN line_no SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN source_line_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN item_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN description SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN qty SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN unit SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN stock_qty SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN unit_price_minor SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN discount_pct SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN tax_type SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN warehouse_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN lot_id SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN lot_no SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN expiry_date SET (pg_attver=152200599256);
ALTER TABLE ONLY public.pur_receipt_line ALTER COLUMN net_minor SET (pg_attver=152200599256);


--
-- Name: pur_receipt_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.pur_receipt_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: pur_receipt_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.pur_receipt_seq_seq OWNED BY public.pur_receipt.seq;


--
-- Name: pur_return; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_return (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    supplier_id uuid NOT NULL,
    receipt_id uuid NOT NULL,
    price_includes_tax boolean NOT NULL,
    CONSTRAINT pur_return_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT pur_return_source_kind_check CHECK (((source_kind IS NULL) OR (source_kind = 'pur_receipt'::text))),
    CONSTRAINT pur_return_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.pur_return ALTER COLUMN workspace_id SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN id SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN doc_no SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN doc_date SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN status SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN row_version SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN notes SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN source_kind SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN source_id SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN created_by SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN created_at SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN updated_at SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN posted_by SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN posted_at SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN voided_by SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN voided_at SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN void_reason SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN seq SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN supplier_id SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN receipt_id SET (pg_attver=152200752272);
ALTER TABLE ONLY public.pur_return ALTER COLUMN price_includes_tax SET (pg_attver=152200752272);


--
-- Name: pur_return_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.pur_return_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    receipt_line_id uuid NOT NULL,
    item_id uuid NOT NULL,
    description text,
    qty numeric(18,4) NOT NULL,
    unit text NOT NULL,
    stock_qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    tax_type text NOT NULL,
    warehouse_id uuid,
    lot_id uuid,
    lot_no text,
    expiry_date date,
    net_minor bigint,
    net_amount bigint,
    tax_amount bigint,
    CONSTRAINT pur_return_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT pur_return_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT pur_return_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT pur_return_line_stock_qty_check CHECK ((stock_qty > (0)::numeric)),
    CONSTRAINT pur_return_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text]))),
    CONSTRAINT pur_return_line_unit_check CHECK ((unit = ANY (ARRAY['stock'::text, 'purchase'::text]))),
    CONSTRAINT pur_return_line_unit_price_minor_check CHECK ((unit_price_minor >= 0))
);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN workspace_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN doc_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN line_no SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN source_line_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN receipt_line_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN item_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN description SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN qty SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN unit SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN stock_qty SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN unit_price_minor SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN discount_pct SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN tax_type SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN warehouse_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN lot_id SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN lot_no SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN expiry_date SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN net_minor SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN net_amount SET (pg_attver=152200797112);
ALTER TABLE ONLY public.pur_return_line ALTER COLUMN tax_amount SET (pg_attver=152200797112);


--
-- Name: pur_return_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.pur_return_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: pur_return_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.pur_return_seq_seq OWNED BY public.pur_return.seq;


--
-- Name: purchase; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.purchase (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    product_id uuid NOT NULL,
    name text NOT NULL,
    quantity bigint NOT NULL,
    cost_minor bigint NOT NULL,
    total_minor bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.purchase ALTER COLUMN workspace_id SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN id SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN product_id SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN name SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN quantity SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN cost_minor SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN total_minor SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN created_at SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN updated_at SET (pg_attver=152196928936);
ALTER TABLE ONLY public.purchase ALTER COLUMN seq SET (pg_attver=152196928936);


--
-- Name: purchase_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.purchase_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: purchase_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.purchase_seq_seq OWNED BY public.purchase.seq;


--
-- Name: quote; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.quote (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    case_id uuid NOT NULL,
    amount_minor bigint NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    status text NOT NULL,
    legal_confirmation boolean DEFAULT false NOT NULL,
    digest text,
    issued_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.quote ALTER COLUMN workspace_id SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN id SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN case_id SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN amount_minor SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN expires_at SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN status SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN legal_confirmation SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN digest SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN issued_at SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN created_at SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN updated_at SET (pg_attver=152197203664);
ALTER TABLE ONLY public.quote ALTER COLUMN seq SET (pg_attver=152197203664);


--
-- Name: quote_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.quote_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: quote_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.quote_seq_seq OWNED BY public.quote.seq;


--
-- Name: receipt; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.receipt (
    session_id uuid,
    key character varying(100) NOT NULL,
    hash character(64) NOT NULL,
    expected_version integer NOT NULL,
    version integer NOT NULL,
    action text NOT NULL,
    result text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    auth_session_id uuid,
    company_id uuid,
    system_scope boolean DEFAULT false NOT NULL,
    api_key_id uuid,
    status_code integer,
    response_body jsonb,
    CONSTRAINT receipt_api_key_response_check CHECK ((((api_key_id IS NULL) = (status_code IS NULL)) AND ((status_code IS NULL) = (response_body IS NULL)) AND ((response_body IS NULL) OR (jsonb_typeof(response_body) = 'object'::text)))),
    CONSTRAINT receipt_scope_check CHECK ((((((((session_id IS NOT NULL))::integer + ((auth_session_id IS NOT NULL))::integer) + (system_scope)::integer) + ((api_key_id IS NOT NULL))::integer) = 1) AND ((session_id IS NULL) = (company_id IS NOT NULL))))
);
ALTER TABLE ONLY public.receipt ALTER COLUMN session_id SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN key SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN hash SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN expected_version SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN version SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN action SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN result SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN created_at SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN seq SET (pg_attver=152196661296);
ALTER TABLE ONLY public.receipt ALTER COLUMN auth_session_id SET (pg_attver=152198457744);
ALTER TABLE ONLY public.receipt ALTER COLUMN company_id SET (pg_attver=152198458496);
ALTER TABLE ONLY public.receipt ALTER COLUMN system_scope SET (pg_attver=152199235248);
ALTER TABLE ONLY public.receipt ALTER COLUMN api_key_id SET (pg_attver=152205996184);
ALTER TABLE ONLY public.receipt ALTER COLUMN status_code SET (pg_attver=152205997024);
ALTER TABLE ONLY public.receipt ALTER COLUMN response_body SET (pg_attver=152205997472);


--
-- Name: receipt_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.receipt_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: receipt_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.receipt_seq_seq OWNED BY public.receipt.seq;


--
-- Name: rtl_member; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_member (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    member_no text NOT NULL,
    member_no_key text NOT NULL,
    name text NOT NULL,
    phone text,
    phone_key text,
    email text,
    birthday date,
    joined_on date NOT NULL,
    notes text,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT rtl_member_phone_key_check CHECK (((phone_key IS NULL) OR (phone_key <> ''::text))),
    CONSTRAINT rtl_member_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN workspace_id SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN id SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN member_no SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN member_no_key SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN name SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN phone SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN phone_key SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN email SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN birthday SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN joined_on SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN notes SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN archived_at SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN row_version SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN created_at SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN updated_at SET (pg_attver=152201532200);
ALTER TABLE ONLY public.rtl_member ALTER COLUMN seq SET (pg_attver=152201532200);


--
-- Name: rtl_member_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.rtl_member_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: rtl_member_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.rtl_member_seq_seq OWNED BY public.rtl_member.seq;


--
-- Name: rtl_price_rule; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_price_rule (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL,
    label text NOT NULL,
    item_id uuid,
    category text,
    price_minor bigint,
    price_includes_tax boolean,
    min_qty numeric(18,4),
    discount_pct numeric(5,2),
    starts_on date,
    ends_on date,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT rtl_price_rule_check CHECK (((starts_on IS NULL) OR (ends_on IS NULL) OR (starts_on <= ends_on))),
    CONSTRAINT rtl_price_rule_check1 CHECK (((item_id IS NULL) <> (category IS NULL))),
    CONSTRAINT rtl_price_rule_check2 CHECK ((((kind = 'special_price'::text) AND (item_id IS NOT NULL) AND (price_minor IS NOT NULL) AND (price_includes_tax IS NOT NULL) AND (min_qty IS NULL) AND (discount_pct IS NULL)) OR ((kind = 'qty_discount'::text) AND (min_qty IS NOT NULL) AND (discount_pct IS NOT NULL) AND (price_minor IS NULL) AND (price_includes_tax IS NULL)))),
    CONSTRAINT rtl_price_rule_discount_pct_check CHECK (((discount_pct > (0)::numeric) AND (discount_pct < (100)::numeric))),
    CONSTRAINT rtl_price_rule_kind_check CHECK ((kind = ANY (ARRAY['special_price'::text, 'qty_discount'::text]))),
    CONSTRAINT rtl_price_rule_min_qty_check CHECK ((min_qty > (0)::numeric)),
    CONSTRAINT rtl_price_rule_price_minor_check CHECK ((price_minor >= 0)),
    CONSTRAINT rtl_price_rule_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN workspace_id SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN id SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN kind SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN label SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN item_id SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN category SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN price_minor SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN price_includes_tax SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN min_qty SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN discount_pct SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN starts_on SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN ends_on SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN archived_at SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN row_version SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN created_at SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN updated_at SET (pg_attver=152201588112);
ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN seq SET (pg_attver=152201588112);


--
-- Name: rtl_price_rule_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.rtl_price_rule_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: rtl_price_rule_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.rtl_price_rule_seq_seq OWNED BY public.rtl_price_rule.seq;


--
-- Name: rtl_store_sale; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_store_sale (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    warehouse_id uuid NOT NULL,
    batch_id uuid,
    invoices_registered boolean DEFAULT false NOT NULL,
    registered_invoice_nos jsonb DEFAULT '[]'::jsonb NOT NULL,
    skipped_invoice_nos jsonb DEFAULT '[]'::jsonb NOT NULL,
    payments jsonb DEFAULT '{}'::jsonb NOT NULL,
    skipped_invoice_reasons jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT rtl_store_sale_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT rtl_store_sale_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN workspace_id SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN id SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN doc_no SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN doc_date SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN status SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN row_version SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN notes SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN source_kind SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN source_id SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN created_by SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN created_at SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN updated_at SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN posted_by SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN posted_at SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN voided_by SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN voided_at SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN void_reason SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN seq SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN warehouse_id SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN batch_id SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN invoices_registered SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN registered_invoice_nos SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN skipped_invoice_nos SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN payments SET (pg_attver=152201638616);
ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN skipped_invoice_reasons SET (pg_attver=152205869720);


--
-- Name: rtl_store_sale_invoice; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_store_sale_invoice (
    workspace_id uuid NOT NULL,
    store_sale_id uuid NOT NULL,
    invoice_no text NOT NULL,
    invoice_date date NOT NULL,
    tax_type text NOT NULL,
    total bigint NOT NULL,
    buyer_tax_id text,
    voided boolean DEFAULT false NOT NULL,
    CONSTRAINT rtl_store_sale_invoice_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN workspace_id SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN store_sale_id SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN invoice_no SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN invoice_date SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN tax_type SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN total SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN buyer_tax_id SET (pg_attver=152201728536);
ALTER TABLE ONLY public.rtl_store_sale_invoice ALTER COLUMN voided SET (pg_attver=152201728536);


--
-- Name: rtl_store_sale_key; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_store_sale_key (
    company_id uuid NOT NULL,
    key_kind text NOT NULL,
    key text NOT NULL,
    store_sale_id uuid NOT NULL,
    CONSTRAINT rtl_store_sale_key_key_kind_check CHECK ((key_kind = ANY (ARRAY['invoice'::text, 'txn'::text, 'file'::text])))
);
ALTER TABLE ONLY public.rtl_store_sale_key ALTER COLUMN company_id SET (pg_attver=152201751664);
ALTER TABLE ONLY public.rtl_store_sale_key ALTER COLUMN key_kind SET (pg_attver=152201751664);
ALTER TABLE ONLY public.rtl_store_sale_key ALTER COLUMN key SET (pg_attver=152201751664);
ALTER TABLE ONLY public.rtl_store_sale_key ALTER COLUMN store_sale_id SET (pg_attver=152201751664);


--
-- Name: rtl_store_sale_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rtl_store_sale_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    row_no integer,
    item_id uuid NOT NULL,
    qty numeric(18,4) NOT NULL,
    amount bigint NOT NULL,
    tax_type text NOT NULL,
    invoice_no text,
    txn_no text,
    member_id uuid,
    payment text,
    bundle_snapshot jsonb,
    CONSTRAINT rtl_store_sale_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT rtl_store_sale_line_payment_check CHECK ((payment = ANY (ARRAY['cash'::text, 'card'::text, 'other'::text]))),
    CONSTRAINT rtl_store_sale_line_qty_check CHECK ((qty <> (0)::numeric)),
    CONSTRAINT rtl_store_sale_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN workspace_id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN doc_id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN line_no SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN source_line_id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN row_no SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN item_id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN qty SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN amount SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN tax_type SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN invoice_no SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN txn_no SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN member_id SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN payment SET (pg_attver=152201685440);
ALTER TABLE ONLY public.rtl_store_sale_line ALTER COLUMN bundle_snapshot SET (pg_attver=152201685440);


--
-- Name: rtl_store_sale_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.rtl_store_sale_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: rtl_store_sale_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.rtl_store_sale_seq_seq OWNED BY public.rtl_store_sale.seq;


--
-- Name: sal_channel_account; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_channel_account (
    company_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL,
    display_name text NOT NULL,
    external_shop_id text,
    default_warehouse_id uuid,
    archived_at timestamp with time zone,
    row_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT sal_channel_account_kind_check CHECK ((kind = ANY (ARRAY['shopee'::text, 'momo_supplier'::text, 'momo_store'::text, 'pchome_24h'::text, 'website'::text]))),
    CONSTRAINT sal_channel_account_row_version_check CHECK ((row_version >= 1))
);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN company_id SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN id SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN kind SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN display_name SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN external_shop_id SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN default_warehouse_id SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN archived_at SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN row_version SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN created_at SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN updated_at SET (pg_attver=152199710264);
ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN seq SET (pg_attver=152199710264);


--
-- Name: sal_channel_account_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sal_channel_account_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sal_channel_account_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sal_channel_account_seq_seq OWNED BY public.sal_channel_account.seq;


--
-- Name: sal_deposit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_deposit (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    order_id uuid NOT NULL,
    tax_type text NOT NULL,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    total bigint NOT NULL,
    request_id bigint NOT NULL,
    invoice_no text,
    invoice_date date,
    applied_net bigint DEFAULT 0 NOT NULL,
    applied_tax bigint DEFAULT 0 NOT NULL,
    status text DEFAULT 'requested'::text NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT sal_deposit_applied_net_check CHECK ((applied_net >= 0)),
    CONSTRAINT sal_deposit_applied_tax_check CHECK ((applied_tax >= 0)),
    CONSTRAINT sal_deposit_check CHECK (((total > 0) AND (total = (net + tax)))),
    CONSTRAINT sal_deposit_net_check CHECK ((net >= 0)),
    CONSTRAINT sal_deposit_status_check CHECK ((status = ANY (ARRAY['requested'::text, 'issued'::text, 'withdrawn'::text]))),
    CONSTRAINT sal_deposit_tax_check CHECK ((tax >= 0)),
    CONSTRAINT sal_deposit_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN workspace_id SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN id SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN order_id SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN tax_type SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN net SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN tax SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN total SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN request_id SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN invoice_no SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN invoice_date SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN applied_net SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN applied_tax SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN status SET (pg_attver=152201140664);
ALTER TABLE ONLY public.sal_deposit ALTER COLUMN created_at SET (pg_attver=152201140664);


--
-- Name: sal_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    customer_id uuid,
    warehouse_id uuid NOT NULL,
    delivery_date date,
    price_includes_tax boolean NOT NULL,
    payment_terms text DEFAULT 'cash'::text NOT NULL,
    order_discount bigint DEFAULT 0 NOT NULL,
    channel_account_id uuid,
    channel_order_no text,
    buyer jsonb,
    invoice_by text DEFAULT 'merchant'::text NOT NULL,
    buyer_tax_id text,
    invoice_title text,
    carrier_type text,
    carrier_id_enc text,
    npoban text,
    want_paper boolean DEFAULT false NOT NULL,
    payment_status text DEFAULT 'unpaid'::text NOT NULL,
    paid_at timestamp with time zone,
    payment_note text,
    shortages jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT sal_order_carrier_type_check CHECK ((carrier_type = ANY (ARRAY['3J0002'::text, 'CQ0001'::text, 'vendor'::text]))),
    CONSTRAINT sal_order_check CHECK (((channel_account_id IS NULL) = (channel_order_no IS NULL))),
    CONSTRAINT sal_order_invoice_by_check CHECK ((invoice_by = ANY (ARRAY['merchant'::text, 'platform'::text, 'platform_periodic'::text]))),
    CONSTRAINT sal_order_order_discount_check CHECK ((order_discount >= 0)),
    CONSTRAINT sal_order_payment_status_check CHECK ((payment_status = ANY (ARRAY['paid'::text, 'cod'::text, 'unpaid'::text]))),
    CONSTRAINT sal_order_payment_terms_check CHECK ((payment_terms = ANY (ARRAY['cash'::text, 'monthly'::text]))),
    CONSTRAINT sal_order_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT sal_order_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'confirmed'::text, 'partially_shipped'::text, 'shipped'::text, 'closed'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.sal_order ALTER COLUMN workspace_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN doc_no SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN doc_date SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN status SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN row_version SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN notes SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN source_kind SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN source_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN created_by SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN created_at SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN updated_at SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN posted_by SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN posted_at SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN voided_by SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN voided_at SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN void_reason SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN seq SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN customer_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN warehouse_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN delivery_date SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN price_includes_tax SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN payment_terms SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN order_discount SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN channel_account_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN channel_order_no SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN buyer SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN invoice_by SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN buyer_tax_id SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN invoice_title SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN carrier_type SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN carrier_id_enc SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN npoban SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN want_paper SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN payment_status SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN paid_at SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN payment_note SET (pg_attver=152201002512);
ALTER TABLE ONLY public.sal_order ALTER COLUMN shortages SET (pg_attver=152201002512);


--
-- Name: sal_order_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_order_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    line_kind text NOT NULL,
    item_id uuid,
    description text,
    qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    discount_minor bigint DEFAULT 0 NOT NULL,
    tax_type text NOT NULL,
    bundle_snapshot jsonb,
    warehouse_id uuid,
    applied_rule_id uuid,
    applied_rule_label text,
    rule_removed boolean DEFAULT false NOT NULL,
    shipped_qty numeric(18,4) DEFAULT 0 NOT NULL,
    CONSTRAINT sal_order_line_check CHECK (((line_kind = 'item'::text) = (item_id IS NOT NULL))),
    CONSTRAINT sal_order_line_check1 CHECK (((line_kind = 'adjustment'::text) OR (unit_price_minor >= 0))),
    CONSTRAINT sal_order_line_discount_minor_check CHECK ((discount_minor >= 0)),
    CONSTRAINT sal_order_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT sal_order_line_line_kind_check CHECK ((line_kind = ANY (ARRAY['item'::text, 'adjustment'::text]))),
    CONSTRAINT sal_order_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT sal_order_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT sal_order_line_shipped_qty_check CHECK ((shipped_qty >= (0)::numeric)),
    CONSTRAINT sal_order_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN workspace_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN doc_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN line_no SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN source_line_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN line_kind SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN item_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN description SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN qty SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN unit_price_minor SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN discount_pct SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN discount_minor SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN tax_type SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN bundle_snapshot SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN warehouse_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN applied_rule_id SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN applied_rule_label SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN rule_removed SET (pg_attver=152201084408);
ALTER TABLE ONLY public.sal_order_line ALTER COLUMN shipped_qty SET (pg_attver=152201084408);


--
-- Name: sal_order_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sal_order_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sal_order_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sal_order_seq_seq OWNED BY public.sal_order.seq;


--
-- Name: sal_quote; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_quote (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    customer_id uuid NOT NULL,
    deal_id uuid,
    valid_until date,
    payment_terms text DEFAULT 'cash'::text NOT NULL,
    price_includes_tax boolean NOT NULL,
    order_discount bigint DEFAULT 0 NOT NULL,
    series_id uuid NOT NULL,
    revision integer DEFAULT 1 NOT NULL,
    order_id uuid,
    CONSTRAINT sal_quote_order_discount_check CHECK ((order_discount >= 0)),
    CONSTRAINT sal_quote_payment_terms_check CHECK ((payment_terms = ANY (ARRAY['cash'::text, 'monthly'::text]))),
    CONSTRAINT sal_quote_revision_check CHECK ((revision >= 1)),
    CONSTRAINT sal_quote_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT sal_quote_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'sent'::text, 'accepted'::text, 'declined'::text, 'superseded'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN workspace_id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN doc_no SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN doc_date SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN status SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN row_version SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN notes SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN source_kind SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN source_id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN created_by SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN created_at SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN updated_at SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN posted_by SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN posted_at SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN voided_by SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN voided_at SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN void_reason SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN seq SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN customer_id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN deal_id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN valid_until SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN payment_terms SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN price_includes_tax SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN order_discount SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN series_id SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN revision SET (pg_attver=152200883720);
ALTER TABLE ONLY public.sal_quote ALTER COLUMN order_id SET (pg_attver=152200883720);


--
-- Name: sal_quote_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_quote_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    line_kind text NOT NULL,
    item_id uuid,
    description text,
    qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    discount_minor bigint DEFAULT 0 NOT NULL,
    tax_type text NOT NULL,
    bundle_snapshot jsonb,
    warehouse_id uuid,
    applied_rule_id uuid,
    applied_rule_label text,
    rule_removed boolean DEFAULT false NOT NULL,
    CONSTRAINT sal_quote_line_check CHECK (((line_kind = 'item'::text) = (item_id IS NOT NULL))),
    CONSTRAINT sal_quote_line_check1 CHECK (((line_kind = 'adjustment'::text) OR (unit_price_minor >= 0))),
    CONSTRAINT sal_quote_line_discount_minor_check CHECK ((discount_minor >= 0)),
    CONSTRAINT sal_quote_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT sal_quote_line_line_kind_check CHECK ((line_kind = ANY (ARRAY['item'::text, 'adjustment'::text]))),
    CONSTRAINT sal_quote_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT sal_quote_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT sal_quote_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN workspace_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN doc_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN line_no SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN source_line_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN line_kind SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN item_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN description SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN qty SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN unit_price_minor SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN discount_pct SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN discount_minor SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN tax_type SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN bundle_snapshot SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN warehouse_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN applied_rule_id SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN applied_rule_label SET (pg_attver=152200944536);
ALTER TABLE ONLY public.sal_quote_line ALTER COLUMN rule_removed SET (pg_attver=152200944536);


--
-- Name: sal_quote_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sal_quote_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sal_quote_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sal_quote_seq_seq OWNED BY public.sal_quote.seq;


--
-- Name: sal_return; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_return (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    shipment_id uuid NOT NULL,
    disposition text DEFAULT 'restock'::text NOT NULL,
    adjustment_request_id bigint,
    adjustment_result text,
    adjustment_no text,
    adjustment_date date,
    deposit_applied jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT sal_return_adjustment_result_check CHECK ((adjustment_result = ANY (ARRAY['voided'::text, 'allowance'::text]))),
    CONSTRAINT sal_return_disposition_check CHECK ((disposition = ANY (ARRAY['restock'::text, 'scrap'::text]))),
    CONSTRAINT sal_return_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT sal_return_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.sal_return ALTER COLUMN workspace_id SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN id SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN doc_no SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN doc_date SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN status SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN row_version SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN notes SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN source_kind SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN source_id SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN created_by SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN created_at SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN updated_at SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN posted_by SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN posted_at SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN voided_by SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN voided_at SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN void_reason SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN seq SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN shipment_id SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN disposition SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN adjustment_request_id SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN adjustment_result SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN adjustment_no SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN adjustment_date SET (pg_attver=152201384024);
ALTER TABLE ONLY public.sal_return ALTER COLUMN deposit_applied SET (pg_attver=152201384024);


--
-- Name: sal_return_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_return_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    shipment_line_id uuid NOT NULL,
    line_kind text DEFAULT 'item'::text NOT NULL,
    item_id uuid,
    qty numeric(18,4) NOT NULL,
    allowance_minor bigint DEFAULT 0 NOT NULL,
    tax_type text NOT NULL,
    warehouse_id uuid,
    lot_id uuid,
    amount_minor bigint,
    net_minor bigint,
    net_amount bigint,
    tax_amount bigint,
    allowance_net bigint,
    allowance_tax bigint,
    CONSTRAINT sal_return_line_allowance_minor_check CHECK ((allowance_minor >= 0)),
    CONSTRAINT sal_return_line_check CHECK (((line_kind = 'item'::text) = (item_id IS NOT NULL))),
    CONSTRAINT sal_return_line_check1 CHECK (((line_kind = 'adjustment'::text) OR (qty > (0)::numeric) OR (allowance_minor > 0))),
    CONSTRAINT sal_return_line_line_kind_check CHECK ((line_kind = ANY (ARRAY['item'::text, 'adjustment'::text]))),
    CONSTRAINT sal_return_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT sal_return_line_qty_check CHECK ((qty >= (0)::numeric)),
    CONSTRAINT sal_return_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN workspace_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN doc_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN line_no SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN source_line_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN shipment_line_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN line_kind SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN item_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN qty SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN allowance_minor SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN tax_type SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN warehouse_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN lot_id SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN amount_minor SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN net_minor SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN net_amount SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN tax_amount SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN allowance_net SET (pg_attver=152201444648);
ALTER TABLE ONLY public.sal_return_line ALTER COLUMN allowance_tax SET (pg_attver=152201444648);


--
-- Name: sal_return_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sal_return_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sal_return_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sal_return_seq_seq OWNED BY public.sal_return.seq;


--
-- Name: sal_shipment; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_shipment (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_no text NOT NULL,
    doc_date date NOT NULL,
    status text NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    notes text,
    source_kind text,
    source_id uuid,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL,
    posted_by uuid,
    posted_at timestamp with time zone,
    voided_by uuid,
    voided_at timestamp with time zone,
    void_reason text,
    seq bigint NOT NULL,
    customer_id uuid,
    order_id uuid,
    warehouse_id uuid NOT NULL,
    price_includes_tax boolean NOT NULL,
    payment_terms text DEFAULT 'cash'::text NOT NULL,
    invoice_by text DEFAULT 'merchant'::text NOT NULL,
    carrier text,
    tracking_no text,
    invoice_no text,
    invoice_date date,
    invoice_voided_at timestamp with time zone,
    deposit_net_applied bigint DEFAULT 0 NOT NULL,
    deposit_tax_applied bigint DEFAULT 0 NOT NULL,
    sale_request_id bigint,
    CONSTRAINT sal_shipment_invoice_by_check CHECK ((invoice_by = ANY (ARRAY['merchant'::text, 'platform'::text, 'platform_periodic'::text]))),
    CONSTRAINT sal_shipment_payment_terms_check CHECK ((payment_terms = ANY (ARRAY['cash'::text, 'monthly'::text]))),
    CONSTRAINT sal_shipment_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT sal_shipment_status_check CHECK ((status = ANY (ARRAY['draft'::text, 'posted'::text, 'voided'::text])))
);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN workspace_id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN doc_no SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN doc_date SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN status SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN row_version SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN notes SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN source_kind SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN source_id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN created_by SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN created_at SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN updated_at SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN posted_by SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN posted_at SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN voided_by SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN voided_at SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN void_reason SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN seq SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN customer_id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN order_id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN warehouse_id SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN price_includes_tax SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN payment_terms SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN invoice_by SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN carrier SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN tracking_no SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN invoice_no SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN invoice_date SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN invoice_voided_at SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN deposit_net_applied SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN deposit_tax_applied SET (pg_attver=152201213800);
ALTER TABLE ONLY public.sal_shipment ALTER COLUMN sale_request_id SET (pg_attver=152201213800);


--
-- Name: sal_shipment_deposit; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_shipment_deposit (
    workspace_id uuid NOT NULL,
    shipment_id uuid NOT NULL,
    deposit_id uuid NOT NULL,
    request_id bigint NOT NULL,
    net bigint NOT NULL,
    tax bigint NOT NULL,
    reversed boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT sal_shipment_deposit_net_check CHECK ((net >= 0)),
    CONSTRAINT sal_shipment_deposit_tax_check CHECK ((tax >= 0))
);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN workspace_id SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN shipment_id SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN deposit_id SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN request_id SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN net SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN tax SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN reversed SET (pg_attver=152201344440);
ALTER TABLE ONLY public.sal_shipment_deposit ALTER COLUMN created_at SET (pg_attver=152201344440);


--
-- Name: sal_shipment_line; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sal_shipment_line (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    doc_id uuid NOT NULL,
    line_no integer NOT NULL,
    source_line_id uuid,
    line_kind text NOT NULL,
    item_id uuid,
    description text,
    qty numeric(18,4) NOT NULL,
    unit_price_minor bigint NOT NULL,
    discount_pct numeric(7,4),
    discount_minor bigint DEFAULT 0 NOT NULL,
    tax_type text NOT NULL,
    bundle_snapshot jsonb,
    warehouse_id uuid,
    lot_id uuid,
    lot_no text,
    amount_minor bigint,
    net_minor bigint,
    net_amount bigint,
    tax_amount bigint,
    CONSTRAINT sal_shipment_line_check CHECK (((line_kind = 'item'::text) = (item_id IS NOT NULL))),
    CONSTRAINT sal_shipment_line_check1 CHECK (((line_kind = 'adjustment'::text) OR (unit_price_minor >= 0))),
    CONSTRAINT sal_shipment_line_discount_minor_check CHECK ((discount_minor >= 0)),
    CONSTRAINT sal_shipment_line_discount_pct_check CHECK (((discount_pct >= (0)::numeric) AND (discount_pct <= (100)::numeric))),
    CONSTRAINT sal_shipment_line_line_kind_check CHECK ((line_kind = ANY (ARRAY['item'::text, 'adjustment'::text]))),
    CONSTRAINT sal_shipment_line_line_no_check CHECK ((line_no >= 1)),
    CONSTRAINT sal_shipment_line_qty_check CHECK ((qty > (0)::numeric)),
    CONSTRAINT sal_shipment_line_tax_type_check CHECK ((tax_type = ANY (ARRAY['taxable'::text, 'zero_rated'::text, 'exempt'::text])))
);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN workspace_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN doc_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN line_no SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN source_line_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN line_kind SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN item_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN description SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN qty SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN unit_price_minor SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN discount_pct SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN discount_minor SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN tax_type SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN bundle_snapshot SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN warehouse_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN lot_id SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN lot_no SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN amount_minor SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN net_minor SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN net_amount SET (pg_attver=152201286016);
ALTER TABLE ONLY public.sal_shipment_line ALTER COLUMN tax_amount SET (pg_attver=152201286016);


--
-- Name: sal_shipment_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sal_shipment_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sal_shipment_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sal_shipment_seq_seq OWNED BY public.sal_shipment.seq;


--
-- Name: sales_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sales_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    learning_run_id text,
    buyer_wallet_id uuid NOT NULL,
    status text NOT NULL,
    total_minor bigint NOT NULL,
    paid_minor bigint DEFAULT 0 NOT NULL,
    refunded_minor bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.sales_order ALTER COLUMN workspace_id SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN id SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN learning_run_id SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN buyer_wallet_id SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN status SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN total_minor SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN paid_minor SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN refunded_minor SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN created_at SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN updated_at SET (pg_attver=152196989040);
ALTER TABLE ONLY public.sales_order ALTER COLUMN seq SET (pg_attver=152196989040);


--
-- Name: sales_order_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.sales_order_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: sales_order_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.sales_order_seq_seq OWNED BY public.sales_order.seq;


--
-- Name: service; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.service (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    case_id uuid NOT NULL,
    title text NOT NULL,
    source_case_title text NOT NULL,
    price_source text NOT NULL,
    amount_minor bigint NOT NULL,
    status text NOT NULL,
    paid_minor bigint DEFAULT 0 NOT NULL,
    latest_delivery_id uuid,
    legal_confirmation boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.service ALTER COLUMN workspace_id SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN id SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN case_id SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN title SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN source_case_title SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN price_source SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN amount_minor SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN status SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN paid_minor SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN latest_delivery_id SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN legal_confirmation SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN created_at SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN updated_at SET (pg_attver=152197256872);
ALTER TABLE ONLY public.service ALTER COLUMN seq SET (pg_attver=152197256872);


--
-- Name: service_delivery; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.service_delivery (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    service_id uuid NOT NULL,
    revision bigint NOT NULL,
    artifact_ref text NOT NULL,
    digest text NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN workspace_id SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN id SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN service_id SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN revision SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN artifact_ref SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN digest SET (pg_attver=152197295624);
ALTER TABLE ONLY public.service_delivery ALTER COLUMN seq SET (pg_attver=152197295624);


--
-- Name: service_delivery_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.service_delivery_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: service_delivery_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.service_delivery_seq_seq OWNED BY public.service_delivery.seq;


--
-- Name: service_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.service_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: service_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.service_seq_seq OWNED BY public.service.seq;


--
-- Name: settlement_import; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.settlement_import (
    batch_id uuid NOT NULL,
    workspace_id uuid NOT NULL,
    channel_account_id uuid NOT NULL,
    results jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT settlement_import_results_check CHECK ((jsonb_typeof(results) = 'array'::text))
);
ALTER TABLE ONLY public.settlement_import ALTER COLUMN batch_id SET (pg_attver=152206992144);
ALTER TABLE ONLY public.settlement_import ALTER COLUMN workspace_id SET (pg_attver=152206992144);
ALTER TABLE ONLY public.settlement_import ALTER COLUMN channel_account_id SET (pg_attver=152206992144);
ALTER TABLE ONLY public.settlement_import ALTER COLUMN results SET (pg_attver=152206992144);
ALTER TABLE ONLY public.settlement_import ALTER COLUMN created_at SET (pg_attver=152206992144);


--
-- Name: shipped_cost_lot; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.shipped_cost_lot (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    line_id uuid NOT NULL,
    quantity bigint NOT NULL,
    cost_minor bigint NOT NULL,
    returned bigint DEFAULT 0 NOT NULL
);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN id SET (pg_attver=152197074928);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN workspace_id SET (pg_attver=152197074928);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN line_id SET (pg_attver=152197074928);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN quantity SET (pg_attver=152197074928);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN cost_minor SET (pg_attver=152197074928);
ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN returned SET (pg_attver=152197074928);


--
-- Name: shipped_cost_lot_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.shipped_cost_lot_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: shipped_cost_lot_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.shipped_cost_lot_id_seq OWNED BY public.shipped_cost_lot.id;


--
-- Name: wallet; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.wallet (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    kind text NOT NULL,
    name text NOT NULL,
    balance_minor bigint DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL,
    CONSTRAINT wallet_kind_check CHECK ((kind = ANY (ARRAY['business'::text, 'supplier'::text, 'faucet'::text, 'buyer'::text])))
);
ALTER TABLE ONLY public.wallet ALTER COLUMN workspace_id SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN id SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN kind SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN name SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN balance_minor SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN created_at SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN updated_at SET (pg_attver=152196741360);
ALTER TABLE ONLY public.wallet ALTER COLUMN seq SET (pg_attver=152196741360);


--
-- Name: wallet_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.wallet_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: wallet_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.wallet_seq_seq OWNED BY public.wallet.seq;


--
-- Name: webhook_delivery; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webhook_delivery (
    id bigint NOT NULL,
    workspace_id uuid NOT NULL,
    endpoint_id uuid NOT NULL,
    event_id text NOT NULL,
    attempt integer DEFAULT 0 NOT NULL,
    round_base_attempt integer DEFAULT 0 NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    first_attempt_at timestamp with time zone,
    last_attempt_at timestamp with time zone,
    next_attempt_at timestamp with time zone,
    last_status_code integer,
    last_error text,
    last_response_excerpt text,
    delivered_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT webhook_delivery_attempt_check CHECK ((attempt >= 0)),
    CONSTRAINT webhook_delivery_check CHECK (((round_base_attempt >= 0) AND (round_base_attempt <= attempt))),
    CONSTRAINT webhook_delivery_check1 CHECK (((status = 'delivered'::text) = (delivered_at IS NOT NULL))),
    CONSTRAINT webhook_delivery_last_error_check CHECK ((char_length(last_error) <= 512)),
    CONSTRAINT webhook_delivery_last_response_excerpt_check CHECK ((char_length(last_response_excerpt) <= 512)),
    CONSTRAINT webhook_delivery_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'delivered'::text, 'failed'::text])))
);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN id SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN workspace_id SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN endpoint_id SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN event_id SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN attempt SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN round_base_attempt SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN status SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN first_attempt_at SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN last_attempt_at SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN next_attempt_at SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN last_status_code SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN last_error SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN last_response_excerpt SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN delivered_at SET (pg_attver=152206407096);
ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN created_at SET (pg_attver=152206407096);


--
-- Name: webhook_delivery_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.webhook_delivery_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: webhook_delivery_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.webhook_delivery_id_seq OWNED BY public.webhook_delivery.id;


--
-- Name: webhook_endpoint; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webhook_endpoint (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    url text NOT NULL,
    events text[] NOT NULL,
    secret_enc text NOT NULL,
    previous_secret_enc text,
    previous_expires_at timestamp with time zone,
    status text DEFAULT 'active'::text NOT NULL,
    disabled_reason text,
    consecutive_failure_since timestamp with time zone,
    created_by uuid,
    created_at timestamp with time zone NOT NULL,
    row_version integer DEFAULT 1 NOT NULL,
    consecutive_failures integer DEFAULT 0 NOT NULL,
    probe_after timestamp with time zone,
    CONSTRAINT webhook_endpoint_check CHECK (((status = 'disabled'::text) = (disabled_reason IS NOT NULL))),
    CONSTRAINT webhook_endpoint_check1 CHECK (((previous_secret_enc IS NULL) = (previous_expires_at IS NULL))),
    CONSTRAINT webhook_endpoint_consecutive_failures_check CHECK ((consecutive_failures >= 0)),
    CONSTRAINT webhook_endpoint_disabled_reason_check CHECK ((char_length(disabled_reason) <= 200)),
    CONSTRAINT webhook_endpoint_events_check CHECK ((cardinality(events) >= 1)),
    CONSTRAINT webhook_endpoint_row_version_check CHECK ((row_version >= 1)),
    CONSTRAINT webhook_endpoint_status_check CHECK ((status = ANY (ARRAY['active'::text, 'disabled'::text]))),
    CONSTRAINT webhook_endpoint_url_check CHECK (((char_length(url) >= 1) AND (char_length(url) <= 2000)))
);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN workspace_id SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN id SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN url SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN events SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN secret_enc SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN previous_secret_enc SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN previous_expires_at SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN status SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN disabled_reason SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN consecutive_failure_since SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN created_by SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN created_at SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN row_version SET (pg_attver=152206305232);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN consecutive_failures SET (pg_attver=152207149952);
ALTER TABLE ONLY public.webhook_endpoint ALTER COLUMN probe_after SET (pg_attver=152207152456);


--
-- Name: work_order; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.work_order (
    workspace_id uuid NOT NULL,
    id uuid NOT NULL,
    learning_run_id text,
    bom_id uuid NOT NULL,
    bom_snapshot jsonb NOT NULL,
    quantity bigint NOT NULL,
    status text NOT NULL,
    actual_cost_minor bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    seq bigint NOT NULL
);
ALTER TABLE ONLY public.work_order ALTER COLUMN workspace_id SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN id SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN learning_run_id SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN bom_id SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN bom_snapshot SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN quantity SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN status SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN actual_cost_minor SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN created_at SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN updated_at SET (pg_attver=152197466600);
ALTER TABLE ONLY public.work_order ALTER COLUMN seq SET (pg_attver=152197466600);


--
-- Name: work_order_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.work_order_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: work_order_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.work_order_seq_seq OWNED BY public.work_order.seq;


--
-- Name: workspace; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    session_id uuid,
    generation_id text NOT NULL,
    industry text NOT NULL,
    company_name character varying(100) NOT NULL,
    modules text[] NOT NULL,
    template_version integer NOT NULL,
    schema_version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    tax_id text,
    seq bigint DEFAULT 0 NOT NULL,
    archived_at timestamp with time zone,
    CONSTRAINT workspace_kind_check CHECK (((session_id IS NOT NULL) <> (tax_id IS NOT NULL))),
    CONSTRAINT workspace_tax_id_check CHECK ((tax_id ~ '^[0-9]{8}$'::text))
);
ALTER TABLE ONLY public.workspace ALTER COLUMN id SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN session_id SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN generation_id SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN industry SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN company_name SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN modules SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN template_version SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN schema_version SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN created_at SET (pg_attver=152196628464);
ALTER TABLE ONLY public.workspace ALTER COLUMN tax_id SET (pg_attver=152198333952);
ALTER TABLE ONLY public.workspace ALTER COLUMN seq SET (pg_attver=152198334544);
ALTER TABLE ONLY public.workspace ALTER COLUMN archived_at SET (pg_attver=152198337120);


--
-- Name: workspace_session; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workspace_session (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    token_hash character(64) NOT NULL,
    csrf character(64) NOT NULL,
    version integer DEFAULT 0 NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    rate_start timestamp with time zone DEFAULT now() NOT NULL,
    rate_count integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN id SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN token_hash SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN csrf SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN version SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN last_seen_at SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN rate_start SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN rate_count SET (pg_attver=152196602696);
ALTER TABLE ONLY public.workspace_session ALTER COLUMN created_at SET (pg_attver=152196602696);


--
-- Name: acc_bank_line seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line ALTER COLUMN seq SET DEFAULT nextval('public.acc_bank_line_seq_seq'::regclass);


--
-- Name: acc_bank_statement seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_statement ALTER COLUMN seq SET DEFAULT nextval('public.acc_bank_statement_seq_seq'::regclass);


--
-- Name: acc_expense seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense ALTER COLUMN seq SET DEFAULT nextval('public.acc_expense_seq_seq'::regclass);


--
-- Name: acc_payment seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment ALTER COLUMN seq SET DEFAULT nextval('public.acc_payment_seq_seq'::regclass);


--
-- Name: acc_payout_statement seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement ALTER COLUMN seq SET DEFAULT nextval('public.acc_payout_statement_seq_seq'::regclass);


--
-- Name: acc_receipt seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt ALTER COLUMN seq SET DEFAULT nextval('public.acc_receipt_seq_seq'::regclass);


--
-- Name: acc_settlement seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement ALTER COLUMN seq SET DEFAULT nextval('public.acc_settlement_seq_seq'::regclass);


--
-- Name: adm_attendance seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_attendance ALTER COLUMN seq SET DEFAULT nextval('public.adm_attendance_seq_seq'::regclass);


--
-- Name: adm_change seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_change ALTER COLUMN seq SET DEFAULT nextval('public.adm_change_seq_seq'::regclass);


--
-- Name: adm_equipment seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_equipment ALTER COLUMN seq SET DEFAULT nextval('public.adm_equipment_seq_seq'::regclass);


--
-- Name: adm_notice seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_notice ALTER COLUMN seq SET DEFAULT nextval('public.adm_notice_seq_seq'::regclass);


--
-- Name: adm_request seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request ALTER COLUMN seq SET DEFAULT nextval('public.adm_request_seq_seq'::regclass);


--
-- Name: adm_reservation seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_reservation ALTER COLUMN seq SET DEFAULT nextval('public.adm_reservation_seq_seq'::regclass);


--
-- Name: adm_shift seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_shift ALTER COLUMN seq SET DEFAULT nextval('public.adm_shift_seq_seq'::regclass);


--
-- Name: adm_staff seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_staff ALTER COLUMN seq SET DEFAULT nextval('public.adm_staff_seq_seq'::regclass);


--
-- Name: adm_unit seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_unit ALTER COLUMN seq SET DEFAULT nextval('public.adm_unit_seq_seq'::regclass);


--
-- Name: audit_log id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log ALTER COLUMN id SET DEFAULT nextval('public.audit_log_id_seq'::regclass);


--
-- Name: bg_job id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bg_job ALTER COLUMN id SET DEFAULT nextval('public.bg_job_id_seq'::regclass);


--
-- Name: bom seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom ALTER COLUMN seq SET DEFAULT nextval('public.bom_seq_seq'::regclass);


--
-- Name: channel_order_revision id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order_revision ALTER COLUMN id SET DEFAULT nextval('public.channel_order_revision_id_seq'::regclass);


--
-- Name: consignment_event id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment_event ALTER COLUMN id SET DEFAULT nextval('public.consignment_event_id_seq'::regclass);


--
-- Name: consumed_material_lot id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consumed_material_lot ALTER COLUMN id SET DEFAULT nextval('public.consumed_material_lot_id_seq'::regclass);


--
-- Name: crm_record seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_record ALTER COLUMN seq SET DEFAULT nextval('public.crm_record_seq_seq'::regclass);


--
-- Name: deal_followup seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.deal_followup ALTER COLUMN seq SET DEFAULT nextval('public.deal_followup_seq_seq'::regclass);


--
-- Name: evt_business_event id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_business_event ALTER COLUMN id SET DEFAULT nextval('public.evt_business_event_id_seq'::regclass);


--
-- Name: evt_consumer_failure id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_failure ALTER COLUMN id SET DEFAULT nextval('public.evt_consumer_failure_id_seq'::regclass);


--
-- Name: evt_invoice_request id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_invoice_request ALTER COLUMN id SET DEFAULT nextval('public.evt_invoice_request_id_seq'::regclass);


--
-- Name: inbound_event id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_event ALTER COLUMN id SET DEFAULT nextval('public.inbound_event_id_seq'::regclass);


--
-- Name: inv_adjust seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust ALTER COLUMN seq SET DEFAULT nextval('public.inv_adjust_seq_seq'::regclass);


--
-- Name: inv_count seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count ALTER COLUMN seq SET DEFAULT nextval('public.inv_count_seq_seq'::regclass);


--
-- Name: inv_item seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_item ALTER COLUMN seq SET DEFAULT nextval('public.inv_item_seq_seq'::regclass);


--
-- Name: inv_move id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move ALTER COLUMN id SET DEFAULT nextval('public.inv_move_id_seq'::regclass);


--
-- Name: inv_opening seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening ALTER COLUMN seq SET DEFAULT nextval('public.inv_opening_seq_seq'::regclass);


--
-- Name: inv_transfer seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer ALTER COLUMN seq SET DEFAULT nextval('public.inv_transfer_seq_seq'::regclass);


--
-- Name: inv_warehouse seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_warehouse ALTER COLUMN seq SET DEFAULT nextval('public.inv_warehouse_seq_seq'::regclass);


--
-- Name: learning_session seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_session ALTER COLUMN seq SET DEFAULT nextval('public.learning_session_seq_seq'::regclass);


--
-- Name: ledger seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger ALTER COLUMN seq SET DEFAULT nextval('public.ledger_seq_seq'::regclass);


--
-- Name: logistics_account seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.logistics_account ALTER COLUMN seq SET DEFAULT nextval('public.logistics_account_seq_seq'::regclass);


--
-- Name: mfg_bom seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom ALTER COLUMN seq SET DEFAULT nextval('public.mfg_bom_seq_seq'::regclass);


--
-- Name: mfg_fg_receipt seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt ALTER COLUMN seq SET DEFAULT nextval('public.mfg_fg_receipt_seq_seq'::regclass);


--
-- Name: mfg_issue seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue ALTER COLUMN seq SET DEFAULT nextval('public.mfg_issue_seq_seq'::regclass);


--
-- Name: mfg_material_return seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return ALTER COLUMN seq SET DEFAULT nextval('public.mfg_material_return_seq_seq'::regclass);


--
-- Name: mfg_mrp_run seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_run ALTER COLUMN seq SET DEFAULT nextval('public.mfg_mrp_run_seq_seq'::regclass);


--
-- Name: mfg_work_order seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order ALTER COLUMN seq SET DEFAULT nextval('public.mfg_work_order_seq_seq'::regclass);


--
-- Name: product seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product ALTER COLUMN seq SET DEFAULT nextval('public.product_seq_seq'::regclass);


--
-- Name: product_lot id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product_lot ALTER COLUMN id SET DEFAULT nextval('public.product_lot_id_seq'::regclass);


--
-- Name: pur_order seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order ALTER COLUMN seq SET DEFAULT nextval('public.pur_order_seq_seq'::regclass);


--
-- Name: pur_receipt seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt ALTER COLUMN seq SET DEFAULT nextval('public.pur_receipt_seq_seq'::regclass);


--
-- Name: pur_return seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return ALTER COLUMN seq SET DEFAULT nextval('public.pur_return_seq_seq'::regclass);


--
-- Name: purchase seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.purchase ALTER COLUMN seq SET DEFAULT nextval('public.purchase_seq_seq'::regclass);


--
-- Name: quote seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.quote ALTER COLUMN seq SET DEFAULT nextval('public.quote_seq_seq'::regclass);


--
-- Name: receipt seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt ALTER COLUMN seq SET DEFAULT nextval('public.receipt_seq_seq'::regclass);


--
-- Name: rtl_member seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_member ALTER COLUMN seq SET DEFAULT nextval('public.rtl_member_seq_seq'::regclass);


--
-- Name: rtl_price_rule seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_price_rule ALTER COLUMN seq SET DEFAULT nextval('public.rtl_price_rule_seq_seq'::regclass);


--
-- Name: rtl_store_sale seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale ALTER COLUMN seq SET DEFAULT nextval('public.rtl_store_sale_seq_seq'::regclass);


--
-- Name: sal_channel_account seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_channel_account ALTER COLUMN seq SET DEFAULT nextval('public.sal_channel_account_seq_seq'::regclass);


--
-- Name: sal_order seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order ALTER COLUMN seq SET DEFAULT nextval('public.sal_order_seq_seq'::regclass);


--
-- Name: sal_quote seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote ALTER COLUMN seq SET DEFAULT nextval('public.sal_quote_seq_seq'::regclass);


--
-- Name: sal_return seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return ALTER COLUMN seq SET DEFAULT nextval('public.sal_return_seq_seq'::regclass);


--
-- Name: sal_shipment seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment ALTER COLUMN seq SET DEFAULT nextval('public.sal_shipment_seq_seq'::regclass);


--
-- Name: sales_order seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sales_order ALTER COLUMN seq SET DEFAULT nextval('public.sales_order_seq_seq'::regclass);


--
-- Name: service seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service ALTER COLUMN seq SET DEFAULT nextval('public.service_seq_seq'::regclass);


--
-- Name: service_delivery seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_delivery ALTER COLUMN seq SET DEFAULT nextval('public.service_delivery_seq_seq'::regclass);


--
-- Name: shipped_cost_lot id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shipped_cost_lot ALTER COLUMN id SET DEFAULT nextval('public.shipped_cost_lot_id_seq'::regclass);


--
-- Name: wallet seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.wallet ALTER COLUMN seq SET DEFAULT nextval('public.wallet_seq_seq'::regclass);


--
-- Name: webhook_delivery id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery ALTER COLUMN id SET DEFAULT nextval('public.webhook_delivery_id_seq'::regclass);


--
-- Name: work_order seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.work_order ALTER COLUMN seq SET DEFAULT nextval('public.work_order_seq_seq'::regclass);


--
-- Name: acc_account acc_account_company_id_code_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account
    ADD CONSTRAINT acc_account_company_id_code_key UNIQUE (company_id, code);


--
-- Name: acc_account acc_account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account
    ADD CONSTRAINT acc_account_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_account_role acc_account_role_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account_role
    ADD CONSTRAINT acc_account_role_pkey PRIMARY KEY (company_id, role);


--
-- Name: acc_attachment acc_attachment_company_id_sha256_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment
    ADD CONSTRAINT acc_attachment_company_id_sha256_key UNIQUE (company_id, sha256);


--
-- Name: acc_attachment_holder acc_attachment_holder_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment_holder
    ADD CONSTRAINT acc_attachment_holder_pkey PRIMARY KEY (company_id, attachment_id, account_id);


--
-- Name: acc_attachment_link acc_attachment_link_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment_link
    ADD CONSTRAINT acc_attachment_link_pkey PRIMARY KEY (company_id, owner_kind, owner_id, attachment_id);


--
-- Name: acc_attachment acc_attachment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment
    ADD CONSTRAINT acc_attachment_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_balance acc_balance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_balance
    ADD CONSTRAINT acc_balance_pkey PRIMARY KEY (id);


--
-- Name: acc_bank_account acc_bank_account_company_id_account_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_account
    ADD CONSTRAINT acc_bank_account_company_id_account_id_key UNIQUE (company_id, account_id);


--
-- Name: acc_bank_account acc_bank_account_company_id_bank_code_account_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_account
    ADD CONSTRAINT acc_bank_account_company_id_bank_code_account_no_key UNIQUE (company_id, bank_code, account_no);


--
-- Name: acc_bank_account acc_bank_account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_account
    ADD CONSTRAINT acc_bank_account_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_bank_line acc_bank_line_company_id_bank_account_id_line_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line
    ADD CONSTRAINT acc_bank_line_company_id_bank_account_id_line_key_key UNIQUE (company_id, bank_account_id, line_key);


--
-- Name: acc_bank_line acc_bank_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line
    ADD CONSTRAINT acc_bank_line_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_bank_statement acc_bank_statement_company_id_file_sha256_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_statement
    ADD CONSTRAINT acc_bank_statement_company_id_file_sha256_key UNIQUE (company_id, file_sha256);


--
-- Name: acc_bank_statement acc_bank_statement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_statement
    ADD CONSTRAINT acc_bank_statement_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_bank_suggestion acc_bank_suggestion_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_suggestion
    ADD CONSTRAINT acc_bank_suggestion_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_channel_settlement acc_channel_settlement_company_id_channel_account_id_yyyymm_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_company_id_channel_account_id_yyyymm_key UNIQUE (company_id, channel_account_id, yyyymm);


--
-- Name: acc_channel_settlement acc_channel_settlement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_check acc_check_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_close_ack acc_close_ack_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_close_ack
    ADD CONSTRAINT acc_close_ack_pkey PRIMARY KEY (company_id, period, step);


--
-- Name: acc_company_setting acc_company_setting_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_company_setting
    ADD CONSTRAINT acc_company_setting_pkey PRIMARY KEY (company_id);


--
-- Name: acc_expense acc_expense_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense
    ADD CONSTRAINT acc_expense_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_expense acc_expense_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense
    ADD CONSTRAINT acc_expense_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: acc_fee_input_pending acc_fee_input_pending_company_id_voucher_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_fee_input_pending
    ADD CONSTRAINT acc_fee_input_pending_company_id_voucher_id_key UNIQUE (company_id, voucher_id);


--
-- Name: acc_fee_input_pending acc_fee_input_pending_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_fee_input_pending
    ADD CONSTRAINT acc_fee_input_pending_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_input_doc acc_input_doc_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_doc
    ADD CONSTRAINT acc_input_doc_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_input_doc_source acc_input_doc_source_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_doc_source
    ADD CONSTRAINT acc_input_doc_source_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_input_import_row acc_input_import_row_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_import_row
    ADD CONSTRAINT acc_input_import_row_key UNIQUE (company_id, vat_period, seller_tax_id, invoice_no) DEFERRABLE;


--
-- Name: acc_input_import_row acc_input_import_row_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_import_row
    ADD CONSTRAINT acc_input_import_row_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_item_match acc_item_match_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_item_match
    ADD CONSTRAINT acc_item_match_pkey PRIMARY KEY (id);


--
-- Name: acc_open_item acc_open_item_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_open_item
    ADD CONSTRAINT acc_open_item_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_opening_draft acc_opening_draft_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_opening_draft
    ADD CONSTRAINT acc_opening_draft_pkey PRIMARY KEY (company_id);


--
-- Name: acc_payment_alloc acc_payment_alloc_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment_alloc
    ADD CONSTRAINT acc_payment_alloc_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_payment_alloc acc_payment_alloc_workspace_id_doc_id_line_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment_alloc
    ADD CONSTRAINT acc_payment_alloc_workspace_id_doc_id_line_no_key UNIQUE (workspace_id, doc_id, line_no);


--
-- Name: acc_payment acc_payment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment
    ADD CONSTRAINT acc_payment_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_payment acc_payment_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment
    ADD CONSTRAINT acc_payment_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_bank_clear
    ADD CONSTRAINT acc_payout_bank_clear_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_payout_line acc_payout_line_company_id_statement_id_line_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_line
    ADD CONSTRAINT acc_payout_line_company_id_statement_id_line_seq_key UNIQUE (company_id, statement_id, line_seq);


--
-- Name: acc_payout_line acc_payout_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_line
    ADD CONSTRAINT acc_payout_line_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_payout_match acc_payout_match_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_match
    ADD CONSTRAINT acc_payout_match_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_payout_statement acc_payout_statement_company_id_channel_account_id_statemen_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement
    ADD CONSTRAINT acc_payout_statement_company_id_channel_account_id_statemen_key UNIQUE (company_id, channel_account_id, statement_key, version);


--
-- Name: acc_payout_statement acc_payout_statement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement
    ADD CONSTRAINT acc_payout_statement_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_period acc_period_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_period
    ADD CONSTRAINT acc_period_pkey PRIMARY KEY (company_id, period);


--
-- Name: acc_posting_log acc_posting_log_event_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_posting_log
    ADD CONSTRAINT acc_posting_log_event_id_key UNIQUE (event_id);


--
-- Name: acc_posting_log acc_posting_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_posting_log
    ADD CONSTRAINT acc_posting_log_pkey PRIMARY KEY (company_id, event_id);


--
-- Name: acc_question acc_question_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_question
    ADD CONSTRAINT acc_question_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_receipt_alloc acc_receipt_alloc_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt_alloc
    ADD CONSTRAINT acc_receipt_alloc_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_receipt_alloc acc_receipt_alloc_workspace_id_doc_id_line_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt_alloc
    ADD CONSTRAINT acc_receipt_alloc_workspace_id_doc_id_line_no_key UNIQUE (workspace_id, doc_id, line_no);


--
-- Name: acc_receipt acc_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt
    ADD CONSTRAINT acc_receipt_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_receipt acc_receipt_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt
    ADD CONSTRAINT acc_receipt_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: acc_recurring acc_recurring_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring
    ADD CONSTRAINT acc_recurring_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_recurring_run acc_recurring_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring_run
    ADD CONSTRAINT acc_recurring_run_pkey PRIMARY KEY (company_id, recurring_id, yyyymm);


--
-- Name: acc_settlement_item acc_settlement_item_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement_item
    ADD CONSTRAINT acc_settlement_item_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_settlement_item acc_settlement_item_workspace_id_doc_id_line_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement_item
    ADD CONSTRAINT acc_settlement_item_workspace_id_doc_id_line_no_key UNIQUE (workspace_id, doc_id, line_no);


--
-- Name: acc_settlement acc_settlement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement
    ADD CONSTRAINT acc_settlement_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: acc_settlement acc_settlement_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement
    ADD CONSTRAINT acc_settlement_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: acc_vat_period acc_vat_period_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_vat_period
    ADD CONSTRAINT acc_vat_period_pkey PRIMARY KEY (company_id, period);


--
-- Name: acc_voucher acc_voucher_company_id_source_kind_source_id_source_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_company_id_source_kind_source_id_source_seq_key UNIQUE (company_id, source_kind, source_id, source_seq);


--
-- Name: acc_voucher_line acc_voucher_line_company_id_voucher_id_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher_line
    ADD CONSTRAINT acc_voucher_line_company_id_voucher_id_seq_key UNIQUE (company_id, voucher_id, seq);


--
-- Name: acc_voucher_line acc_voucher_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher_line
    ADD CONSTRAINT acc_voucher_line_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_voucher acc_voucher_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_pkey PRIMARY KEY (company_id, id);


--
-- Name: acc_year acc_year_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_year
    ADD CONSTRAINT acc_year_pkey PRIMARY KEY (company_id, fiscal_year);


--
-- Name: account account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account
    ADD CONSTRAINT account_pkey PRIMARY KEY (id);


--
-- Name: adm_attendance adm_attendance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_attendance
    ADD CONSTRAINT adm_attendance_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_change adm_change_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_change
    ADD CONSTRAINT adm_change_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_equipment adm_equipment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_equipment
    ADD CONSTRAINT adm_equipment_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_notice adm_notice_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_notice
    ADD CONSTRAINT adm_notice_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_request adm_request_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request
    ADD CONSTRAINT adm_request_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_request_transition adm_request_transition_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request_transition
    ADD CONSTRAINT adm_request_transition_pkey PRIMARY KEY (workspace_id, request_id, seq);


--
-- Name: adm_reservation adm_reservation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_reservation
    ADD CONSTRAINT adm_reservation_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_shift adm_shift_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_shift
    ADD CONSTRAINT adm_shift_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_staff adm_staff_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_staff
    ADD CONSTRAINT adm_staff_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: adm_unit adm_unit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_unit
    ADD CONSTRAINT adm_unit_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: api_key api_key_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: api_key api_key_public_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_public_id_key UNIQUE (public_id);


--
-- Name: app_instance app_instance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.app_instance
    ADD CONSTRAINT app_instance_pkey PRIMARY KEY (id);


--
-- Name: audit_log audit_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_pkey PRIMARY KEY (id);


--
-- Name: auth_session auth_session_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_session
    ADD CONSTRAINT auth_session_pkey PRIMARY KEY (id);


--
-- Name: auth_session auth_session_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_session
    ADD CONSTRAINT auth_session_token_hash_key UNIQUE (token_hash);


--
-- Name: auth_token auth_token_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_token
    ADD CONSTRAINT auth_token_pkey PRIMARY KEY (token_hash);


--
-- Name: bg_job bg_job_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bg_job
    ADD CONSTRAINT bg_job_pkey PRIMARY KEY (id);


--
-- Name: bg_worker_heartbeat bg_worker_heartbeat_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bg_worker_heartbeat
    ADD CONSTRAINT bg_worker_heartbeat_pkey PRIMARY KEY (worker_id);


--
-- Name: bom_component bom_component_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom_component
    ADD CONSTRAINT bom_component_pkey PRIMARY KEY (workspace_id, bom_id, idx);


--
-- Name: bom bom_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom
    ADD CONSTRAINT bom_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: channel_connection channel_connection_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_connection
    ADD CONSTRAINT channel_connection_pkey PRIMARY KEY (workspace_id, channel_account_id);


--
-- Name: channel_import_order channel_import_order_batch_id_row_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_order
    ADD CONSTRAINT channel_import_order_batch_id_row_no_key UNIQUE (batch_id, row_no);


--
-- Name: channel_import_order channel_import_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_order
    ADD CONSTRAINT channel_import_order_pkey PRIMARY KEY (batch_id, seq);


--
-- Name: channel_import_progress channel_import_progress_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_progress
    ADD CONSTRAINT channel_import_progress_pkey PRIMARY KEY (batch_id);


--
-- Name: channel_order channel_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order
    ADD CONSTRAINT channel_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: channel_order_revision channel_order_revision_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order_revision
    ADD CONSTRAINT channel_order_revision_pkey PRIMARY KEY (id);


--
-- Name: channel_order channel_order_workspace_id_channel_account_id_external_orde_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order
    ADD CONSTRAINT channel_order_workspace_id_channel_account_id_external_orde_key UNIQUE (workspace_id, channel_account_id, external_order_id);


--
-- Name: channel_pii_cursor channel_pii_cursor_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_pii_cursor
    ADD CONSTRAINT channel_pii_cursor_pkey PRIMARY KEY (singleton);


--
-- Name: channel_rate_bucket channel_rate_bucket_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_rate_bucket
    ADD CONSTRAINT channel_rate_bucket_pkey PRIMARY KEY (channel_account_id);


--
-- Name: consignment_event consignment_event_consignment_id_provider_status_code_occur_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment_event
    ADD CONSTRAINT consignment_event_consignment_id_provider_status_code_occur_key UNIQUE (consignment_id, provider_status_code, occurred_at);


--
-- Name: consignment_event consignment_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment_event
    ADD CONSTRAINT consignment_event_pkey PRIMARY KEY (id);


--
-- Name: consignment consignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: consumed_material_lot consumed_material_lot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consumed_material_lot
    ADD CONSTRAINT consumed_material_lot_pkey PRIMARY KEY (id);


--
-- Name: crm_record crm_record_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_record
    ADD CONSTRAINT crm_record_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: cst_item_cost cst_item_cost_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_item_cost
    ADD CONSTRAINT cst_item_cost_pkey PRIMARY KEY (workspace_id, yyyymm, item_id);


--
-- Name: cst_period cst_period_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_period
    ADD CONSTRAINT cst_period_pkey PRIMARY KEY (workspace_id, yyyymm);


--
-- Name: cst_wo_cost cst_wo_cost_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_wo_cost
    ADD CONSTRAINT cst_wo_cost_pkey PRIMARY KEY (workspace_id, yyyymm, work_order_id);


--
-- Name: cvs_map_session cvs_map_session_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cvs_map_session
    ADD CONSTRAINT cvs_map_session_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: cvs_map_session cvs_map_session_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cvs_map_session
    ADD CONSTRAINT cvs_map_session_token_hash_key UNIQUE (token_hash);


--
-- Name: deal_followup deal_followup_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.deal_followup
    ADD CONSTRAINT deal_followup_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: dev_sandbox_cvs_session dev_sandbox_cvs_session_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_cvs_session
    ADD CONSTRAINT dev_sandbox_cvs_session_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: dev_sandbox_cvs_session dev_sandbox_cvs_session_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_cvs_session
    ADD CONSTRAINT dev_sandbox_cvs_session_token_hash_key UNIQUE (token_hash);


--
-- Name: dev_sandbox_order dev_sandbox_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_order
    ADD CONSTRAINT dev_sandbox_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: dev_sandbox_order dev_sandbox_order_workspace_id_external_order_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_order
    ADD CONSTRAINT dev_sandbox_order_workspace_id_external_order_id_key UNIQUE (workspace_id, external_order_id);


--
-- Name: dev_sandbox_order dev_sandbox_order_workspace_id_invoice_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_order
    ADD CONSTRAINT dev_sandbox_order_workspace_id_invoice_no_key UNIQUE (workspace_id, invoice_no);


--
-- Name: doc_sequence doc_sequence_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.doc_sequence
    ADD CONSTRAINT doc_sequence_pkey PRIMARY KEY (company_id, doc_code, yyyymm);


--
-- Name: einvoice_allowance einvoice_allowance_company_id_allowance_number_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance
    ADD CONSTRAINT einvoice_allowance_company_id_allowance_number_key UNIQUE (company_id, allowance_number);


--
-- Name: einvoice_allowance_line einvoice_allowance_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance_line
    ADD CONSTRAINT einvoice_allowance_line_pkey PRIMARY KEY (allowance_id, seq);


--
-- Name: einvoice_allowance einvoice_allowance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance
    ADD CONSTRAINT einvoice_allowance_pkey PRIMARY KEY (id);


--
-- Name: einvoice_channel_mode einvoice_channel_mode_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_channel_mode
    ADD CONSTRAINT einvoice_channel_mode_pkey PRIMARY KEY (id);


--
-- Name: einvoice_line einvoice_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_line
    ADD CONSTRAINT einvoice_line_pkey PRIMARY KEY (invoice_id, seq);


--
-- Name: einvoice einvoice_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice
    ADD CONSTRAINT einvoice_pkey PRIMARY KEY (id);


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_platform_reminder
    ADD CONSTRAINT einvoice_platform_reminder_pkey PRIMARY KEY (id);


--
-- Name: einvoice_reconcile_run einvoice_reconcile_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_reconcile_run
    ADD CONSTRAINT einvoice_reconcile_run_pkey PRIMARY KEY (company_id, run_on);


--
-- Name: einvoice_setting einvoice_setting_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_setting
    ADD CONSTRAINT einvoice_setting_pkey PRIMARY KEY (company_id);


--
-- Name: einvoice_track einvoice_track_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_track
    ADD CONSTRAINT einvoice_track_pkey PRIMARY KEY (company_id, period, track, start_no);


--
-- Name: einvoice_trial einvoice_trial_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_trial
    ADD CONSTRAINT einvoice_trial_pkey PRIMARY KEY (id);


--
-- Name: einvoice_void einvoice_void_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_void
    ADD CONSTRAINT einvoice_void_pkey PRIMARY KEY (id);


--
-- Name: engagement_assignment engagement_assignment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_assignment
    ADD CONSTRAINT engagement_assignment_pkey PRIMARY KEY (engagement_id, account_id);


--
-- Name: engagement_invite engagement_invite_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_invite
    ADD CONSTRAINT engagement_invite_pkey PRIMARY KEY (id);


--
-- Name: engagement engagement_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement
    ADD CONSTRAINT engagement_pkey PRIMARY KEY (id);


--
-- Name: erp_company_setting erp_company_setting_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.erp_company_setting
    ADD CONSTRAINT erp_company_setting_pkey PRIMARY KEY (company_id);


--
-- Name: evt_business_event evt_business_event_company_id_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_business_event
    ADD CONSTRAINT evt_business_event_company_id_seq_key UNIQUE (company_id, seq);


--
-- Name: evt_business_event evt_business_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_business_event
    ADD CONSTRAINT evt_business_event_pkey PRIMARY KEY (id);


--
-- Name: evt_company_seq evt_company_seq_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_company_seq
    ADD CONSTRAINT evt_company_seq_pkey PRIMARY KEY (company_id);


--
-- Name: evt_consumer_cursor evt_consumer_cursor_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_cursor
    ADD CONSTRAINT evt_consumer_cursor_pkey PRIMARY KEY (consumer, company_id);


--
-- Name: evt_consumer_failure evt_consumer_failure_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_failure
    ADD CONSTRAINT evt_consumer_failure_pkey PRIMARY KEY (id);


--
-- Name: evt_invoice_request evt_invoice_request_company_id_source_kind_source_id_kind_s_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_invoice_request
    ADD CONSTRAINT evt_invoice_request_company_id_source_kind_source_id_kind_s_key UNIQUE (company_id, source_kind, source_id, kind, seq);


--
-- Name: evt_invoice_request evt_invoice_request_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_invoice_request
    ADD CONSTRAINT evt_invoice_request_pkey PRIMARY KEY (id);


--
-- Name: firm_invitation firm_invitation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_invitation
    ADD CONSTRAINT firm_invitation_pkey PRIMARY KEY (id);


--
-- Name: firm_invitation firm_invitation_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_invitation
    ADD CONSTRAINT firm_invitation_token_hash_key UNIQUE (token_hash);


--
-- Name: firm_member firm_member_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_member
    ADD CONSTRAINT firm_member_pkey PRIMARY KEY (firm_id, account_id);


--
-- Name: firm firm_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm
    ADD CONSTRAINT firm_pkey PRIMARY KEY (id);


--
-- Name: goose_db_version goose_db_version_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.goose_db_version
    ADD CONSTRAINT goose_db_version_pkey PRIMARY KEY (id);


--
-- Name: guide_state guide_state_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.guide_state
    ADD CONSTRAINT guide_state_pkey PRIMARY KEY (workspace_id);


--
-- Name: history history_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.history
    ADD CONSTRAINT history_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: imp_batch imp_batch_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_batch
    ADD CONSTRAINT imp_batch_pkey PRIMARY KEY (id);


--
-- Name: imp_format imp_format_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_format
    ADD CONSTRAINT imp_format_pkey PRIMARY KEY (company_id, kind, header_hash);


--
-- Name: imp_row imp_row_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_row
    ADD CONSTRAINT imp_row_pkey PRIMARY KEY (batch_id, row_no);


--
-- Name: inbound_event inbound_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_event
    ADD CONSTRAINT inbound_event_pkey PRIMARY KEY (id);


--
-- Name: inbound_rate inbound_rate_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_rate
    ADD CONSTRAINT inbound_rate_pkey PRIMARY KEY (source, route_token);


--
-- Name: inbound_reject inbound_reject_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_reject
    ADD CONSTRAINT inbound_reject_pkey PRIMARY KEY (source, day);


--
-- Name: integration_credential integration_credential_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.integration_credential
    ADD CONSTRAINT integration_credential_pkey PRIMARY KEY (id);


--
-- Name: inv_adjust_line inv_adjust_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust_line
    ADD CONSTRAINT inv_adjust_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_adjust inv_adjust_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust
    ADD CONSTRAINT inv_adjust_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_adjust inv_adjust_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust
    ADD CONSTRAINT inv_adjust_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: inv_balance inv_balance_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_balance
    ADD CONSTRAINT inv_balance_pkey PRIMARY KEY (workspace_id, item_id, warehouse_id, lot_key);


--
-- Name: inv_bundle_line inv_bundle_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_bundle_line
    ADD CONSTRAINT inv_bundle_line_pkey PRIMARY KEY (workspace_id, bundle_item_id, component_item_id);


--
-- Name: inv_count_line inv_count_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count_line
    ADD CONSTRAINT inv_count_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_count_line inv_count_line_workspace_id_doc_id_item_id_lot_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count_line
    ADD CONSTRAINT inv_count_line_workspace_id_doc_id_item_id_lot_id_key UNIQUE NULLS NOT DISTINCT (workspace_id, doc_id, item_id, lot_id);


--
-- Name: inv_count inv_count_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count
    ADD CONSTRAINT inv_count_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_count inv_count_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count
    ADD CONSTRAINT inv_count_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: inv_item inv_item_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_item
    ADD CONSTRAINT inv_item_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_item inv_item_workspace_id_code_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_item
    ADD CONSTRAINT inv_item_workspace_id_code_key_key UNIQUE (workspace_id, code_key);


--
-- Name: inv_lot inv_lot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_lot
    ADD CONSTRAINT inv_lot_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_lot inv_lot_workspace_id_item_id_lot_no_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_lot
    ADD CONSTRAINT inv_lot_workspace_id_item_id_lot_no_key_key UNIQUE (workspace_id, item_id, lot_no_key);


--
-- Name: inv_move inv_move_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_pkey PRIMARY KEY (id);


--
-- Name: inv_opening_line inv_opening_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening_line
    ADD CONSTRAINT inv_opening_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_opening inv_opening_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening
    ADD CONSTRAINT inv_opening_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_opening inv_opening_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening
    ADD CONSTRAINT inv_opening_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: inv_transfer_line inv_transfer_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer_line
    ADD CONSTRAINT inv_transfer_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_transfer inv_transfer_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer
    ADD CONSTRAINT inv_transfer_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_transfer inv_transfer_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer
    ADD CONSTRAINT inv_transfer_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: inv_warehouse inv_warehouse_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_warehouse
    ADD CONSTRAINT inv_warehouse_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: inv_warehouse inv_warehouse_workspace_id_code_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_warehouse
    ADD CONSTRAINT inv_warehouse_workspace_id_code_key_key UNIQUE (workspace_id, code_key);


--
-- Name: invitation invitation_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.invitation
    ADD CONSTRAINT invitation_pkey PRIMARY KEY (id);


--
-- Name: invitation invitation_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.invitation
    ADD CONSTRAINT invitation_token_hash_key UNIQUE (token_hash);


--
-- Name: known_device known_device_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.known_device
    ADD CONSTRAINT known_device_pkey PRIMARY KEY (token_hash);


--
-- Name: learning_checkpoint learning_checkpoint_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_checkpoint
    ADD CONSTRAINT learning_checkpoint_pkey PRIMARY KEY (workspace_id, session_id, step_id);


--
-- Name: learning_session learning_session_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_session
    ADD CONSTRAINT learning_session_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: learning_session learning_session_workspace_id_run_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_session
    ADD CONSTRAINT learning_session_workspace_id_run_id_key UNIQUE (workspace_id, run_id);


--
-- Name: ledger_entry ledger_entry_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger_entry
    ADD CONSTRAINT ledger_entry_pkey PRIMARY KEY (workspace_id, ledger_id, idx);


--
-- Name: ledger ledger_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: login_attempt login_attempt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.login_attempt
    ADD CONSTRAINT login_attempt_pkey PRIMARY KEY (key_hash);


--
-- Name: logistics_account logistics_account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.logistics_account
    ADD CONSTRAINT logistics_account_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: logistics_account logistics_account_route_token_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.logistics_account
    ADD CONSTRAINT logistics_account_route_token_key UNIQUE (route_token);


--
-- Name: membership membership_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.membership
    ADD CONSTRAINT membership_pkey PRIMARY KEY (company_id, account_id);


--
-- Name: membership_role membership_role_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.membership_role
    ADD CONSTRAINT membership_role_pkey PRIMARY KEY (company_id, account_id, role);


--
-- Name: mfg_bom_line mfg_bom_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom_line
    ADD CONSTRAINT mfg_bom_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_bom_line mfg_bom_line_workspace_id_bom_id_component_item_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom_line
    ADD CONSTRAINT mfg_bom_line_workspace_id_bom_id_component_item_id_key UNIQUE (workspace_id, bom_id, component_item_id);


--
-- Name: mfg_bom mfg_bom_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom
    ADD CONSTRAINT mfg_bom_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_bom mfg_bom_workspace_id_item_id_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom
    ADD CONSTRAINT mfg_bom_workspace_id_item_id_version_key UNIQUE (workspace_id, item_id, version);


--
-- Name: mfg_fg_receipt mfg_fg_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_fg_receipt mfg_fg_receipt_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: mfg_issue_line mfg_issue_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue_line
    ADD CONSTRAINT mfg_issue_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_issue mfg_issue_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue
    ADD CONSTRAINT mfg_issue_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_issue mfg_issue_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue
    ADD CONSTRAINT mfg_issue_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: mfg_material_return_line mfg_material_return_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return_line
    ADD CONSTRAINT mfg_material_return_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_material_return mfg_material_return_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return
    ADD CONSTRAINT mfg_material_return_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_material_return mfg_material_return_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return
    ADD CONSTRAINT mfg_material_return_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: mfg_mrp_line mfg_mrp_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_line
    ADD CONSTRAINT mfg_mrp_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_mrp_line mfg_mrp_line_workspace_id_run_id_line_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_line
    ADD CONSTRAINT mfg_mrp_line_workspace_id_run_id_line_no_key UNIQUE (workspace_id, run_id, line_no);


--
-- Name: mfg_mrp_run mfg_mrp_run_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_run
    ADD CONSTRAINT mfg_mrp_run_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_wo_material mfg_wo_material_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_wo_material
    ADD CONSTRAINT mfg_wo_material_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_work_order mfg_work_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: mfg_work_order mfg_work_order_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: order_line order_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_line
    ADD CONSTRAINT order_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: outbound_event outbound_event_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbound_event
    ADD CONSTRAINT outbound_event_pkey PRIMARY KEY (id);


--
-- Name: outbound_event outbound_event_workspace_id_dedup_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbound_event
    ADD CONSTRAINT outbound_event_workspace_id_dedup_key_key UNIQUE (workspace_id, dedup_key);


--
-- Name: outbound_event outbound_event_workspace_id_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbound_event
    ADD CONSTRAINT outbound_event_workspace_id_id_key UNIQUE (workspace_id, id);


--
-- Name: party_bank_account party_bank_account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_bank_account
    ADD CONSTRAINT party_bank_account_pkey PRIMARY KEY (company_id, bank_code, account_no);


--
-- Name: party_trade_profile party_trade_profile_company_id_collection_code_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_trade_profile
    ADD CONSTRAINT party_trade_profile_company_id_collection_code_key_key UNIQUE (company_id, collection, code_key);


--
-- Name: party_trade_profile party_trade_profile_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_trade_profile
    ADD CONSTRAINT party_trade_profile_pkey PRIMARY KEY (company_id, party_id);


--
-- Name: product_lot product_lot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product_lot
    ADD CONSTRAINT product_lot_pkey PRIMARY KEY (id);


--
-- Name: product product_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product
    ADD CONSTRAINT product_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_order_line pur_order_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order_line
    ADD CONSTRAINT pur_order_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_order pur_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order
    ADD CONSTRAINT pur_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_order pur_order_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order
    ADD CONSTRAINT pur_order_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: pur_receipt_line pur_receipt_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt_line
    ADD CONSTRAINT pur_receipt_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_receipt pur_receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt
    ADD CONSTRAINT pur_receipt_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_receipt pur_receipt_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt
    ADD CONSTRAINT pur_receipt_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: pur_return_line pur_return_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_return pur_return_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return
    ADD CONSTRAINT pur_return_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: pur_return pur_return_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return
    ADD CONSTRAINT pur_return_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: purchase purchase_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.purchase
    ADD CONSTRAINT purchase_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: quote quote_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: receipt receipt_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt
    ADD CONSTRAINT receipt_pkey PRIMARY KEY (seq);


--
-- Name: rtl_member rtl_member_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_member
    ADD CONSTRAINT rtl_member_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: rtl_member rtl_member_workspace_id_member_no_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_member
    ADD CONSTRAINT rtl_member_workspace_id_member_no_key_key UNIQUE (workspace_id, member_no_key);


--
-- Name: rtl_price_rule rtl_price_rule_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_price_rule
    ADD CONSTRAINT rtl_price_rule_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: rtl_store_sale_invoice rtl_store_sale_invoice_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_invoice
    ADD CONSTRAINT rtl_store_sale_invoice_pkey PRIMARY KEY (workspace_id, store_sale_id, invoice_no);


--
-- Name: rtl_store_sale_key rtl_store_sale_key_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_key
    ADD CONSTRAINT rtl_store_sale_key_pkey PRIMARY KEY (company_id, key_kind, key);


--
-- Name: rtl_store_sale_line rtl_store_sale_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_line
    ADD CONSTRAINT rtl_store_sale_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: rtl_store_sale rtl_store_sale_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale
    ADD CONSTRAINT rtl_store_sale_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: rtl_store_sale rtl_store_sale_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale
    ADD CONSTRAINT rtl_store_sale_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: sal_channel_account sal_channel_account_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_channel_account
    ADD CONSTRAINT sal_channel_account_pkey PRIMARY KEY (company_id, id);


--
-- Name: sal_deposit sal_deposit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_deposit
    ADD CONSTRAINT sal_deposit_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_order_line sal_order_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order_line
    ADD CONSTRAINT sal_order_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_order sal_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_order sal_order_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: sal_quote_line sal_quote_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote_line
    ADD CONSTRAINT sal_quote_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_quote sal_quote_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_quote sal_quote_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: sal_quote sal_quote_workspace_id_series_id_revision_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_workspace_id_series_id_revision_key UNIQUE (workspace_id, series_id, revision);


--
-- Name: sal_return_line sal_return_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_return sal_return_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return
    ADD CONSTRAINT sal_return_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_return sal_return_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return
    ADD CONSTRAINT sal_return_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: sal_shipment_deposit sal_shipment_deposit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_deposit
    ADD CONSTRAINT sal_shipment_deposit_pkey PRIMARY KEY (workspace_id, shipment_id, deposit_id);


--
-- Name: sal_shipment_line sal_shipment_line_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_line
    ADD CONSTRAINT sal_shipment_line_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_shipment sal_shipment_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: sal_shipment sal_shipment_workspace_id_doc_no_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_workspace_id_doc_no_key UNIQUE (workspace_id, doc_no);


--
-- Name: sales_order sales_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sales_order
    ADD CONSTRAINT sales_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: service_delivery service_delivery_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_delivery
    ADD CONSTRAINT service_delivery_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: service service_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service
    ADD CONSTRAINT service_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: settlement_import settlement_import_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.settlement_import
    ADD CONSTRAINT settlement_import_pkey PRIMARY KEY (batch_id);


--
-- Name: shipped_cost_lot shipped_cost_lot_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shipped_cost_lot
    ADD CONSTRAINT shipped_cost_lot_pkey PRIMARY KEY (id);


--
-- Name: wallet wallet_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.wallet
    ADD CONSTRAINT wallet_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: webhook_delivery webhook_delivery_endpoint_id_event_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery
    ADD CONSTRAINT webhook_delivery_endpoint_id_event_id_key UNIQUE (endpoint_id, event_id);


--
-- Name: webhook_delivery webhook_delivery_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery
    ADD CONSTRAINT webhook_delivery_pkey PRIMARY KEY (id);


--
-- Name: webhook_endpoint webhook_endpoint_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoint
    ADD CONSTRAINT webhook_endpoint_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: work_order work_order_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.work_order
    ADD CONSTRAINT work_order_pkey PRIMARY KEY (workspace_id, id);


--
-- Name: workspace workspace_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace
    ADD CONSTRAINT workspace_pkey PRIMARY KEY (id);


--
-- Name: workspace workspace_session_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace
    ADD CONSTRAINT workspace_session_id_key UNIQUE (session_id);


--
-- Name: workspace_session workspace_session_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_session
    ADD CONSTRAINT workspace_session_pkey PRIMARY KEY (id);


--
-- Name: workspace_session workspace_session_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace_session
    ADD CONSTRAINT workspace_session_token_hash_key UNIQUE (token_hash);


--
-- Name: acc_account_channel_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_account_channel_key ON public.acc_account USING btree (company_id, channel_account_id) WHERE (channel_account_id IS NOT NULL);


--
-- Name: acc_account_parent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_account_parent_idx ON public.acc_account USING btree (company_id, parent_id);


--
-- Name: acc_account_role_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_account_role_account_idx ON public.acc_account_role USING btree (company_id, account_id);


--
-- Name: acc_attachment_link_attachment_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_attachment_link_attachment_idx ON public.acc_attachment_link USING btree (company_id, attachment_id);


--
-- Name: acc_balance_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_balance_key ON public.acc_balance USING btree (company_id, account_id, period, COALESCE(party_kind, ''::text), COALESCE(party_id, '00000000-0000-0000-0000-000000000000'::uuid));


--
-- Name: acc_bank_line_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_line_account_idx ON public.acc_bank_line USING btree (company_id, bank_account_id, txn_date);


--
-- Name: acc_bank_line_account_voucher_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_bank_line_account_voucher_key ON public.acc_bank_line USING btree (company_id, bank_account_id, voucher_id) WHERE ((status = 'matched'::text) AND (voucher_id IS NOT NULL));


--
-- Name: acc_bank_line_matched_doc_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_bank_line_matched_doc_key ON public.acc_bank_line USING btree (company_id, matched_kind, matched_id) WHERE ((status = 'matched'::text) AND (matched_kind <> 'acc_voucher'::text));


--
-- Name: acc_bank_line_matched_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_line_matched_idx ON public.acc_bank_line USING btree (company_id, matched_kind, matched_id);


--
-- Name: acc_bank_line_statement_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_line_statement_idx ON public.acc_bank_line USING btree (company_id, statement_id, line_no);


--
-- Name: acc_bank_line_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_line_status_idx ON public.acc_bank_line USING btree (company_id, status);


--
-- Name: acc_bank_line_voucher_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_line_voucher_idx ON public.acc_bank_line USING btree (company_id, voucher_id);


--
-- Name: acc_bank_statement_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_statement_account_idx ON public.acc_bank_statement USING btree (company_id, bank_account_id, period_to);


--
-- Name: acc_bank_suggestion_line_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_bank_suggestion_line_idx ON public.acc_bank_suggestion USING btree (company_id, line_id);


--
-- Name: acc_check_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_check_status_idx ON public.acc_check USING btree (company_id, status, due_date);


--
-- Name: acc_expense_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_expense_account_idx ON public.acc_expense USING btree (workspace_id, account_id, doc_date);


--
-- Name: acc_expense_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_expense_list_idx ON public.acc_expense USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: acc_fee_input_pending_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_fee_input_pending_open_idx ON public.acc_fee_input_pending USING btree (company_id, vat_period) WHERE (input_doc_id IS NULL);


--
-- Name: acc_input_doc_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_input_doc_key_idx ON public.acc_input_doc USING btree (company_id, seller_tax_id, doc_no) WHERE (status = 'active'::text);


--
-- Name: acc_input_doc_period_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_input_doc_period_idx ON public.acc_input_doc USING btree (company_id, vat_period, doc_date);


--
-- Name: acc_input_doc_source_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_input_doc_source_doc_idx ON public.acc_input_doc_source USING btree (company_id, input_doc_id);


--
-- Name: acc_input_doc_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_input_doc_source_idx ON public.acc_input_doc USING btree (company_id, source_kind, source_id);


--
-- Name: acc_input_doc_source_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_input_doc_source_key_idx ON public.acc_input_doc_source USING btree (company_id, source_kind, source_id) WHERE (status = 'active'::text);


--
-- Name: acc_input_import_row_seller_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_input_import_row_seller_idx ON public.acc_input_import_row USING btree (company_id, seller_tax_id, invoice_no);


--
-- Name: acc_item_match_credit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_item_match_credit_idx ON public.acc_item_match USING btree (company_id, credit_item_id);


--
-- Name: acc_item_match_debit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_item_match_debit_idx ON public.acc_item_match USING btree (company_id, debit_item_id);


--
-- Name: acc_item_match_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_item_match_source_idx ON public.acc_item_match USING btree (company_id, source_kind, source_id);


--
-- Name: acc_open_item_line_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_open_item_line_key ON public.acc_open_item USING btree (company_id, origin_voucher_line_id) WHERE (origin_voucher_line_id IS NOT NULL);


--
-- Name: acc_open_item_opening_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_open_item_opening_idx ON public.acc_open_item USING btree (company_id, account_id) WHERE ((doc_kind = 'acc_opening'::text) AND (origin_voucher_line_id IS NULL));


--
-- Name: acc_open_item_party_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_open_item_party_idx ON public.acc_open_item USING btree (company_id, account_id, party_kind, party_id, status);


--
-- Name: acc_payment_alloc_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_payment_alloc_item_idx ON public.acc_payment_alloc USING btree (workspace_id, open_item_id);


--
-- Name: acc_payment_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_payment_list_idx ON public.acc_payment USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: acc_payout_bank_clear_statement_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_payout_bank_clear_statement_idx ON public.acc_payout_bank_clear USING btree (company_id, statement_id);


--
-- Name: acc_payout_match_active_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_payout_match_active_key ON public.acc_payout_match USING btree (company_id, statement_id) WHERE (reversed_at IS NULL);


--
-- Name: acc_payout_statement_channel_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_payout_statement_channel_idx ON public.acc_payout_statement USING btree (company_id, channel_account_id, period_to);


--
-- Name: acc_payout_statement_supersedes_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_payout_statement_supersedes_key ON public.acc_payout_statement USING btree (company_id, supersedes_id) WHERE (supersedes_id IS NOT NULL);


--
-- Name: acc_posting_log_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_posting_log_status_idx ON public.acc_posting_log USING btree (company_id, status, seq);


--
-- Name: acc_question_owner_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_question_owner_idx ON public.acc_question USING btree (company_id, owner_kind, owner_id);


--
-- Name: acc_question_parent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_question_parent_idx ON public.acc_question USING btree (company_id, parent_id);


--
-- Name: acc_receipt_alloc_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_receipt_alloc_item_idx ON public.acc_receipt_alloc USING btree (workspace_id, open_item_id);


--
-- Name: acc_receipt_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_receipt_list_idx ON public.acc_receipt USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: acc_recurring_due_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_recurring_due_idx ON public.acc_recurring USING btree (next_run_on) WHERE (archived_at IS NULL);


--
-- Name: acc_recurring_run_voucher_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_recurring_run_voucher_idx ON public.acc_recurring_run USING btree (company_id, voucher_id);


--
-- Name: acc_recurring_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_recurring_source_idx ON public.acc_recurring USING btree (company_id, source_voucher_id);


--
-- Name: acc_settlement_item_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_settlement_item_item_idx ON public.acc_settlement_item USING btree (workspace_id, open_item_id);


--
-- Name: acc_settlement_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_settlement_list_idx ON public.acc_settlement USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: acc_voucher_date_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_voucher_date_idx ON public.acc_voucher USING btree (company_id, voucher_date DESC, seq DESC);


--
-- Name: acc_voucher_doc_no_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX acc_voucher_doc_no_key ON public.acc_voucher USING btree (company_id, doc_no) WHERE (doc_no IS NOT NULL);


--
-- Name: acc_voucher_line_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_voucher_line_account_idx ON public.acc_voucher_line USING btree (company_id, account_id);


--
-- Name: acc_voucher_period_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_voucher_period_idx ON public.acc_voucher USING btree (company_id, period, status);


--
-- Name: acc_voucher_source_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX acc_voucher_source_doc_idx ON public.acc_voucher USING btree (company_id, source_doc_kind, source_doc_id) WHERE (source_doc_id IS NOT NULL);


--
-- Name: account_email_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX account_email_key_idx ON public.account USING btree (email_key);


--
-- Name: adm_attendance_staff_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_attendance_staff_idx ON public.adm_attendance USING btree (workspace_id, staff_id);


--
-- Name: adm_attendance_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_attendance_unit_idx ON public.adm_attendance USING btree (workspace_id, unit_id);


--
-- Name: adm_attendance_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_attendance_workspace_idx ON public.adm_attendance USING btree (workspace_id, seq);


--
-- Name: adm_change_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_change_workspace_idx ON public.adm_change USING btree (workspace_id, seq);


--
-- Name: adm_equipment_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_equipment_unit_idx ON public.adm_equipment USING btree (workspace_id, unit_id);


--
-- Name: adm_equipment_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_equipment_workspace_idx ON public.adm_equipment USING btree (workspace_id, seq);


--
-- Name: adm_notice_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_notice_unit_idx ON public.adm_notice USING btree (workspace_id, unit_id);


--
-- Name: adm_notice_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_notice_workspace_idx ON public.adm_notice USING btree (workspace_id, seq);


--
-- Name: adm_request_staff_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_request_staff_idx ON public.adm_request USING btree (workspace_id, staff_id);


--
-- Name: adm_request_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_request_unit_idx ON public.adm_request USING btree (workspace_id, unit_id);


--
-- Name: adm_request_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_request_workspace_idx ON public.adm_request USING btree (workspace_id, seq);


--
-- Name: adm_reservation_equipment_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_reservation_equipment_idx ON public.adm_reservation USING btree (workspace_id, equipment_id);


--
-- Name: adm_reservation_staff_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_reservation_staff_idx ON public.adm_reservation USING btree (workspace_id, staff_id);


--
-- Name: adm_reservation_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_reservation_workspace_idx ON public.adm_reservation USING btree (workspace_id, seq);


--
-- Name: adm_shift_staff_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_shift_staff_idx ON public.adm_shift USING btree (workspace_id, staff_id);


--
-- Name: adm_shift_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_shift_unit_idx ON public.adm_shift USING btree (workspace_id, unit_id);


--
-- Name: adm_shift_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_shift_workspace_idx ON public.adm_shift USING btree (workspace_id, seq);


--
-- Name: adm_staff_unit_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_staff_unit_idx ON public.adm_staff USING btree (workspace_id, unit_id);


--
-- Name: adm_staff_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_staff_workspace_idx ON public.adm_staff USING btree (workspace_id, seq);


--
-- Name: adm_unit_parent_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_unit_parent_idx ON public.adm_unit USING btree (workspace_id, parent_id);


--
-- Name: adm_unit_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX adm_unit_workspace_idx ON public.adm_unit USING btree (workspace_id, seq);


--
-- Name: api_key_id_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX api_key_id_key ON public.api_key USING btree (id);


--
-- Name: api_key_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX api_key_workspace_idx ON public.api_key USING btree (workspace_id, created_at DESC);


--
-- Name: audit_log_account_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_log_account_at_idx ON public.audit_log USING btree (account_id, at DESC, id DESC) WHERE (company_id IS NULL);


--
-- Name: audit_log_company_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX audit_log_company_at_idx ON public.audit_log USING btree (company_id, at DESC, id DESC);


--
-- Name: auth_session_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX auth_session_account_idx ON public.auth_session USING btree (account_id);


--
-- Name: auth_session_expires_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX auth_session_expires_at_idx ON public.auth_session USING btree (expires_at);


--
-- Name: auth_session_last_seen_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX auth_session_last_seen_at_idx ON public.auth_session USING btree (last_seen_at);


--
-- Name: auth_token_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX auth_token_account_idx ON public.auth_token USING btree (account_id, purpose);


--
-- Name: auth_token_expires_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX auth_token_expires_at_idx ON public.auth_token USING btree (expires_at);


--
-- Name: bg_job_company_dedup_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX bg_job_company_dedup_idx ON public.bg_job USING btree (company_id, dedup_key) NULLS NOT DISTINCT WHERE (dedup_key IS NOT NULL);


--
-- Name: bg_job_company_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX bg_job_company_status_idx ON public.bg_job USING btree (company_id, status);


--
-- Name: bg_job_due_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX bg_job_due_idx ON public.bg_job USING btree (run_after, id) WHERE (status = ANY (ARRAY['queued'::text, 'failed'::text, 'running'::text]));


--
-- Name: bom_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX bom_workspace_seq_idx ON public.bom USING btree (workspace_id, seq);


--
-- Name: channel_import_order_pending_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX channel_import_order_pending_idx ON public.channel_import_order USING btree (batch_id, seq) WHERE (status = 'pending'::text);


--
-- Name: channel_import_progress_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX channel_import_progress_workspace_idx ON public.channel_import_progress USING btree (workspace_id, channel_account_id);


--
-- Name: channel_order_attention_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX channel_order_attention_idx ON public.channel_order USING btree (workspace_id) WHERE (attention IS NOT NULL);


--
-- Name: channel_order_revision_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX channel_order_revision_order_idx ON public.channel_order_revision USING btree (workspace_id, channel_order_id, id);


--
-- Name: channel_order_sales_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX channel_order_sales_order_idx ON public.channel_order USING btree (workspace_id, sales_order_id) WHERE (sales_order_id IS NOT NULL);


--
-- Name: consignment_channel_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consignment_channel_order_idx ON public.consignment USING btree (workspace_id, channel_order_id) WHERE (channel_order_id IS NOT NULL);


--
-- Name: consignment_event_consignment_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consignment_event_consignment_idx ON public.consignment_event USING btree (workspace_id, consignment_id, occurred_at);


--
-- Name: consignment_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consignment_list_idx ON public.consignment USING btree (workspace_id, created_at DESC, id DESC);


--
-- Name: consignment_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consignment_open_idx ON public.consignment USING btree (workspace_id) WHERE (closed_at IS NULL);


--
-- Name: consignment_provider_ref_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX consignment_provider_ref_key ON public.consignment USING btree (workspace_id, provider, provider_ref) WHERE (provider_ref IS NOT NULL);


--
-- Name: consignment_sales_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consignment_sales_order_idx ON public.consignment USING btree (workspace_id, sales_order_id) WHERE (sales_order_id IS NOT NULL);


--
-- Name: consignment_tracking_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX consignment_tracking_key ON public.consignment USING btree (workspace_id, carrier, tracking_number) WHERE ((tracking_number IS NOT NULL) AND (status <> 'void'::text));


--
-- Name: consumed_material_lot_work_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX consumed_material_lot_work_order_idx ON public.consumed_material_lot USING btree (workspace_id, work_order_id, id);


--
-- Name: crm_record_page_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX crm_record_page_idx ON public.crm_record USING btree (workspace_id, collection, updated_at DESC, id);


--
-- Name: crm_record_workspace_collection_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX crm_record_workspace_collection_seq_idx ON public.crm_record USING btree (workspace_id, collection, seq);


--
-- Name: cst_item_cost_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX cst_item_cost_item_idx ON public.cst_item_cost USING btree (workspace_id, item_id, yyyymm DESC);


--
-- Name: cst_wo_cost_wo_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX cst_wo_cost_wo_idx ON public.cst_wo_cost USING btree (workspace_id, work_order_id, yyyymm DESC);


--
-- Name: cvs_map_session_expires_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX cvs_map_session_expires_idx ON public.cvs_map_session USING btree (workspace_id, expires_at);


--
-- Name: deal_followup_deal_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX deal_followup_deal_seq_idx ON public.deal_followup USING btree (workspace_id, deal_id, seq);


--
-- Name: dev_sandbox_cvs_session_expires_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX dev_sandbox_cvs_session_expires_idx ON public.dev_sandbox_cvs_session USING btree (workspace_id, expires_at);


--
-- Name: dev_sandbox_order_updated_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX dev_sandbox_order_updated_idx ON public.dev_sandbox_order USING btree (workspace_id, updated_at, id);


--
-- Name: einvoice_allowance_invoice_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_allowance_invoice_idx ON public.einvoice_allowance USING btree (invoice_id);


--
-- Name: einvoice_allowance_issued_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_allowance_issued_at_idx ON public.einvoice_allowance USING btree (company_id, issued_at);


--
-- Name: einvoice_allowance_request_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_allowance_request_idx ON public.einvoice_allowance USING btree (company_id, request_id);


--
-- Name: einvoice_allowance_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_allowance_status_idx ON public.einvoice_allowance USING btree (company_id, status);


--
-- Name: einvoice_allowance_unstored_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_allowance_unstored_idx ON public.einvoice_allowance USING btree (company_id, store_checked_at NULLS FIRST, issued_at, id) WHERE (status = 'issued'::text);


--
-- Name: einvoice_channel_mode_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_channel_mode_idx ON public.einvoice_channel_mode USING btree (company_id, channel_account_id, effective_from DESC);


--
-- Name: einvoice_external_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_external_source_idx ON public.einvoice USING btree (company_id, source_kind, source_id) WHERE (origin = 'external'::text);


--
-- Name: einvoice_issued_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_issued_at_idx ON public.einvoice USING btree (company_id, issued_at);


--
-- Name: einvoice_number_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX einvoice_number_idx ON public.einvoice USING btree (company_id, period, number) WHERE ((number IS NOT NULL) AND (status <> 'withdrawn'::text));


--
-- Name: einvoice_period_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_period_idx ON public.einvoice USING btree (company_id, period);


--
-- Name: einvoice_platform_reminder_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_platform_reminder_idx ON public.einvoice_platform_reminder USING btree (company_id, status, created_at);


--
-- Name: einvoice_request_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_request_idx ON public.einvoice USING btree (company_id, request_id);


--
-- Name: einvoice_source_live_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX einvoice_source_live_idx ON public.einvoice USING btree (company_id, source_kind, source_id, source_seq) WHERE ((origin = 'system'::text) AND (source_id IS NOT NULL) AND (status <> ALL (ARRAY['withdrawn'::text, 'voided'::text, 'cancelled'::text])));


--
-- Name: einvoice_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_status_idx ON public.einvoice USING btree (company_id, status, created_at);


--
-- Name: einvoice_trial_company_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_trial_company_idx ON public.einvoice_trial USING btree (company_id, created_at);


--
-- Name: einvoice_unstored_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_unstored_idx ON public.einvoice USING btree (company_id, store_checked_at NULLS FIRST, issued_at, id) WHERE ((status = 'issued'::text) AND (origin = 'system'::text));


--
-- Name: einvoice_void_invoice_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_void_invoice_idx ON public.einvoice_void USING btree (invoice_id);


--
-- Name: einvoice_void_request_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX einvoice_void_request_idx ON public.einvoice_void USING btree (company_id, request_id);


--
-- Name: engagement_assignment_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX engagement_assignment_account_idx ON public.engagement_assignment USING btree (account_id);


--
-- Name: engagement_firm_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX engagement_firm_idx ON public.engagement USING btree (firm_id, status);


--
-- Name: engagement_invite_company_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX engagement_invite_company_idx ON public.engagement_invite USING btree (company_id, invitee_key) WHERE (initiated_by = 'company'::text);


--
-- Name: engagement_invite_firm_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX engagement_invite_firm_idx ON public.engagement_invite USING btree (firm_id, invitee_key) WHERE (initiated_by = 'firm'::text);


--
-- Name: engagement_invite_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX engagement_invite_id_idx ON public.engagement USING btree (invite_id);


--
-- Name: engagement_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX engagement_open_idx ON public.engagement USING btree (company_id, firm_id) WHERE (status = ANY (ARRAY['pending'::text, 'active'::text]));


--
-- Name: evt_business_event_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evt_business_event_doc_idx ON public.evt_business_event USING btree (company_id, doc_kind, doc_id);


--
-- Name: evt_business_event_type_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evt_business_event_type_idx ON public.evt_business_event USING btree (company_id, event_type, seq);


--
-- Name: evt_consumer_failure_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evt_consumer_failure_idx ON public.evt_consumer_failure USING btree (consumer, company_id, at DESC);


--
-- Name: evt_invoice_request_status_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX evt_invoice_request_status_idx ON public.evt_invoice_request USING btree (company_id, status, id);


--
-- Name: firm_invitation_firm_email_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX firm_invitation_firm_email_idx ON public.firm_invitation USING btree (firm_id, email_key);


--
-- Name: firm_member_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX firm_member_account_idx ON public.firm_member USING btree (account_id);


--
-- Name: history_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX history_workspace_seq_idx ON public.history USING btree (workspace_id, seq) WHERE (seq IS NOT NULL);


--
-- Name: history_workspace_version_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX history_workspace_version_idx ON public.history USING btree (workspace_id, version);


--
-- Name: imp_batch_file; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX imp_batch_file ON public.imp_batch USING btree (company_id, file_sha256, created_at);


--
-- Name: imp_batch_pending; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX imp_batch_pending ON public.imp_batch USING btree (created_at) WHERE (status <> 'committed'::text);


--
-- Name: inbound_event_dedup_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX inbound_event_dedup_idx ON public.inbound_event USING btree (workspace_id, source, dedup_key);


--
-- Name: inbound_rate_window_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inbound_rate_window_idx ON public.inbound_rate USING btree (window_start);


--
-- Name: integration_credential_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX integration_credential_key ON public.integration_credential USING btree (company_id, kind, ref);


--
-- Name: inv_adjust_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_adjust_line_doc_idx ON public.inv_adjust_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: inv_adjust_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_adjust_list_idx ON public.inv_adjust USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: inv_balance_warehouse_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_balance_warehouse_idx ON public.inv_balance USING btree (workspace_id, warehouse_id);


--
-- Name: inv_bundle_line_component_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_bundle_line_component_idx ON public.inv_bundle_line USING btree (workspace_id, component_item_id);


--
-- Name: inv_count_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_count_line_doc_idx ON public.inv_count_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: inv_count_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_count_list_idx ON public.inv_count USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: inv_item_barcode_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX inv_item_barcode_key ON public.inv_item USING btree (workspace_id, barcode) WHERE (barcode IS NOT NULL);


--
-- Name: inv_item_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_item_seq_idx ON public.inv_item USING btree (workspace_id, seq);


--
-- Name: inv_move_balance_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_move_balance_idx ON public.inv_move USING btree (workspace_id, item_id, warehouse_id);


--
-- Name: inv_move_date_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_move_date_idx ON public.inv_move USING btree (workspace_id, doc_date);


--
-- Name: inv_move_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_move_doc_idx ON public.inv_move USING btree (workspace_id, doc_kind, doc_id);


--
-- Name: inv_move_lot_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_move_lot_idx ON public.inv_move USING btree (workspace_id, lot_id) WHERE (lot_id IS NOT NULL);


--
-- Name: inv_move_reverses_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX inv_move_reverses_key ON public.inv_move USING btree (reverses_move_id) WHERE (reverses_move_id IS NOT NULL);


--
-- Name: inv_move_warehouse_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_move_warehouse_idx ON public.inv_move USING btree (workspace_id, warehouse_id, id);


--
-- Name: inv_opening_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_opening_line_doc_idx ON public.inv_opening_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: inv_opening_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_opening_list_idx ON public.inv_opening USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: inv_transfer_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_transfer_line_doc_idx ON public.inv_transfer_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: inv_transfer_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inv_transfer_list_idx ON public.inv_transfer USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: inv_warehouse_subcontractor_party_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX inv_warehouse_subcontractor_party_idx ON public.inv_warehouse USING btree (workspace_id, party_id) WHERE (kind = 'subcontractor'::text);


--
-- Name: invitation_company_email_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX invitation_company_email_idx ON public.invitation USING btree (company_id, email_key);


--
-- Name: known_device_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX known_device_account_idx ON public.known_device USING btree (account_id);


--
-- Name: known_device_expires_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX known_device_expires_at_idx ON public.known_device USING btree (expires_at);


--
-- Name: learning_session_active_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX learning_session_active_idx ON public.learning_session USING btree (workspace_id) WHERE active;


--
-- Name: learning_session_workspace_path_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX learning_session_workspace_path_idx ON public.learning_session USING btree (workspace_id, path, seq);


--
-- Name: ledger_entry_wallet_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ledger_entry_wallet_idx ON public.ledger_entry USING btree (workspace_id, wallet_id);


--
-- Name: ledger_workspace_reference_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ledger_workspace_reference_idx ON public.ledger USING btree (workspace_id, reference_id);


--
-- Name: ledger_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ledger_workspace_seq_idx ON public.ledger USING btree (workspace_id, seq);


--
-- Name: login_attempt_updated_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX login_attempt_updated_at_idx ON public.login_attempt USING btree (updated_at);


--
-- Name: membership_account_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX membership_account_idx ON public.membership USING btree (account_id);


--
-- Name: mfg_bom_active_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX mfg_bom_active_key ON public.mfg_bom USING btree (workspace_id, item_id) WHERE (status = 'active'::text);


--
-- Name: mfg_bom_line_bom_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_bom_line_bom_idx ON public.mfg_bom_line USING btree (workspace_id, bom_id, line_no);


--
-- Name: mfg_bom_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_bom_seq_idx ON public.mfg_bom USING btree (workspace_id, seq);


--
-- Name: mfg_fg_receipt_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_fg_receipt_list_idx ON public.mfg_fg_receipt USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: mfg_fg_receipt_wo_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_fg_receipt_wo_idx ON public.mfg_fg_receipt USING btree (workspace_id, work_order_id);


--
-- Name: mfg_issue_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_issue_line_doc_idx ON public.mfg_issue_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: mfg_issue_line_material_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_issue_line_material_idx ON public.mfg_issue_line USING btree (workspace_id, wo_material_id);


--
-- Name: mfg_issue_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_issue_list_idx ON public.mfg_issue USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: mfg_issue_wo_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_issue_wo_idx ON public.mfg_issue USING btree (workspace_id, work_order_id);


--
-- Name: mfg_material_return_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_material_return_line_doc_idx ON public.mfg_material_return_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: mfg_material_return_line_material_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_material_return_line_material_idx ON public.mfg_material_return_line USING btree (workspace_id, wo_material_id);


--
-- Name: mfg_material_return_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_material_return_list_idx ON public.mfg_material_return USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: mfg_material_return_wo_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_material_return_wo_idx ON public.mfg_material_return USING btree (workspace_id, work_order_id);


--
-- Name: mfg_mrp_run_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_mrp_run_seq_idx ON public.mfg_mrp_run USING btree (workspace_id, seq);


--
-- Name: mfg_wo_material_wo_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_wo_material_wo_idx ON public.mfg_wo_material USING btree (workspace_id, work_order_id, line_no);


--
-- Name: mfg_work_order_bom_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_work_order_bom_idx ON public.mfg_work_order USING btree (workspace_id, bom_id);


--
-- Name: mfg_work_order_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_work_order_item_idx ON public.mfg_work_order USING btree (workspace_id, item_id, status);


--
-- Name: mfg_work_order_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX mfg_work_order_list_idx ON public.mfg_work_order USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: order_line_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX order_line_order_idx ON public.order_line USING btree (workspace_id, order_id, idx);


--
-- Name: order_line_product_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX order_line_product_idx ON public.order_line USING btree (workspace_id, product_id);


--
-- Name: outbound_event_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX outbound_event_workspace_idx ON public.outbound_event USING btree (workspace_id, created_at);


--
-- Name: party_bank_account_party_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX party_bank_account_party_idx ON public.party_bank_account USING btree (company_id, party_id);


--
-- Name: party_trade_profile_tax_id_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX party_trade_profile_tax_id_key ON public.party_trade_profile USING btree (company_id, collection, tax_id) WHERE (tax_id IS NOT NULL);


--
-- Name: product_lot_product_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX product_lot_product_idx ON public.product_lot USING btree (workspace_id, product_id, id);


--
-- Name: product_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX product_workspace_seq_idx ON public.product USING btree (workspace_id, seq);


--
-- Name: pur_order_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_order_line_doc_idx ON public.pur_order_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: pur_order_line_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_order_line_item_idx ON public.pur_order_line USING btree (workspace_id, item_id);


--
-- Name: pur_order_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_order_list_idx ON public.pur_order USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: pur_receipt_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_receipt_line_doc_idx ON public.pur_receipt_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: pur_receipt_line_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_receipt_line_source_idx ON public.pur_receipt_line USING btree (workspace_id, source_line_id) WHERE (source_line_id IS NOT NULL);


--
-- Name: pur_receipt_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_receipt_list_idx ON public.pur_receipt USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: pur_receipt_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_receipt_source_idx ON public.pur_receipt USING btree (workspace_id, source_id) WHERE (source_id IS NOT NULL);


--
-- Name: pur_return_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_return_line_doc_idx ON public.pur_return_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: pur_return_line_receipt_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_return_line_receipt_idx ON public.pur_return_line USING btree (workspace_id, receipt_line_id);


--
-- Name: pur_return_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_return_list_idx ON public.pur_return USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: pur_return_receipt_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX pur_return_receipt_idx ON public.pur_return USING btree (workspace_id, receipt_id);


--
-- Name: purchase_product_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX purchase_product_idx ON public.purchase USING btree (workspace_id, product_id);


--
-- Name: purchase_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX purchase_workspace_seq_idx ON public.purchase USING btree (workspace_id, seq);


--
-- Name: quote_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX quote_workspace_seq_idx ON public.quote USING btree (workspace_id, seq);


--
-- Name: receipt_api_key_created_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX receipt_api_key_created_at_idx ON public.receipt USING btree (created_at) WHERE (api_key_id IS NOT NULL);


--
-- Name: receipt_api_key_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX receipt_api_key_key_idx ON public.receipt USING btree (api_key_id, key) WHERE (api_key_id IS NOT NULL);


--
-- Name: receipt_auth_company_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX receipt_auth_company_key_idx ON public.receipt USING btree (auth_session_id, company_id, key) WHERE (auth_session_id IS NOT NULL);


--
-- Name: receipt_production_created_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX receipt_production_created_at_idx ON public.receipt USING btree (created_at) WHERE (auth_session_id IS NOT NULL);


--
-- Name: receipt_session_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX receipt_session_key_idx ON public.receipt USING btree (session_id, key) WHERE (session_id IS NOT NULL);


--
-- Name: receipt_session_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX receipt_session_seq_idx ON public.receipt USING btree (session_id, seq);


--
-- Name: receipt_system_company_key_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX receipt_system_company_key_idx ON public.receipt USING btree (company_id, key) WHERE system_scope;


--
-- Name: receipt_system_created_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX receipt_system_created_at_idx ON public.receipt USING btree (created_at) WHERE system_scope;


--
-- Name: rtl_member_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_member_list_idx ON public.rtl_member USING btree (workspace_id, seq);


--
-- Name: rtl_member_phone_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX rtl_member_phone_key ON public.rtl_member USING btree (workspace_id, phone_key) WHERE (phone_key IS NOT NULL);


--
-- Name: rtl_price_rule_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_price_rule_list_idx ON public.rtl_price_rule USING btree (workspace_id, seq);


--
-- Name: rtl_store_sale_key_sale_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_store_sale_key_sale_idx ON public.rtl_store_sale_key USING btree (company_id, store_sale_id);


--
-- Name: rtl_store_sale_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_store_sale_line_doc_idx ON public.rtl_store_sale_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: rtl_store_sale_line_member_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_store_sale_line_member_idx ON public.rtl_store_sale_line USING btree (workspace_id, member_id) WHERE (member_id IS NOT NULL);


--
-- Name: rtl_store_sale_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX rtl_store_sale_list_idx ON public.rtl_store_sale USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: sal_channel_account_company_shop_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX sal_channel_account_company_shop_key ON public.sal_channel_account USING btree (company_id, kind, external_shop_id) WHERE (external_shop_id IS NOT NULL);


--
-- Name: sal_channel_account_shop_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX sal_channel_account_shop_key ON public.sal_channel_account USING btree (kind, external_shop_id) WHERE (external_shop_id IS NOT NULL);


--
-- Name: sal_deposit_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_deposit_order_idx ON public.sal_deposit USING btree (workspace_id, order_id);


--
-- Name: sal_order_channel_key; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX sal_order_channel_key ON public.sal_order USING btree (workspace_id, channel_account_id, channel_order_no) WHERE (channel_account_id IS NOT NULL);


--
-- Name: sal_order_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_order_line_doc_idx ON public.sal_order_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: sal_order_line_item_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_order_line_item_idx ON public.sal_order_line USING btree (workspace_id, item_id);


--
-- Name: sal_order_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_order_list_idx ON public.sal_order USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: sal_order_open_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_order_open_idx ON public.sal_order USING btree (workspace_id) WHERE (status = ANY (ARRAY['confirmed'::text, 'partially_shipped'::text]));


--
-- Name: sal_quote_deal_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_quote_deal_idx ON public.sal_quote USING btree (workspace_id, deal_id) WHERE (deal_id IS NOT NULL);


--
-- Name: sal_quote_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_quote_line_doc_idx ON public.sal_quote_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: sal_quote_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_quote_list_idx ON public.sal_quote USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: sal_return_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_return_line_doc_idx ON public.sal_return_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: sal_return_line_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_return_line_source_idx ON public.sal_return_line USING btree (workspace_id, shipment_line_id);


--
-- Name: sal_return_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_return_list_idx ON public.sal_return USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: sal_return_request_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_return_request_idx ON public.sal_return USING btree (adjustment_request_id) WHERE (adjustment_request_id IS NOT NULL);


--
-- Name: sal_return_shipment_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_return_shipment_idx ON public.sal_return USING btree (workspace_id, shipment_id);


--
-- Name: sal_shipment_line_doc_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_shipment_line_doc_idx ON public.sal_shipment_line USING btree (workspace_id, doc_id, line_no);


--
-- Name: sal_shipment_line_source_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_shipment_line_source_idx ON public.sal_shipment_line USING btree (workspace_id, source_line_id) WHERE (source_line_id IS NOT NULL);


--
-- Name: sal_shipment_list_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_shipment_list_idx ON public.sal_shipment USING btree (workspace_id, doc_date DESC, seq DESC);


--
-- Name: sal_shipment_order_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_shipment_order_idx ON public.sal_shipment USING btree (workspace_id, order_id) WHERE (order_id IS NOT NULL);


--
-- Name: sal_shipment_request_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sal_shipment_request_idx ON public.sal_shipment USING btree (sale_request_id) WHERE (sale_request_id IS NOT NULL);


--
-- Name: sales_order_buyer_wallet_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sales_order_buyer_wallet_idx ON public.sales_order USING btree (workspace_id, buyer_wallet_id);


--
-- Name: sales_order_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX sales_order_workspace_seq_idx ON public.sales_order USING btree (workspace_id, seq);


--
-- Name: service_delivery_service_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX service_delivery_service_seq_idx ON public.service_delivery USING btree (workspace_id, service_id, seq);


--
-- Name: service_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX service_workspace_seq_idx ON public.service USING btree (workspace_id, seq);


--
-- Name: settlement_import_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX settlement_import_workspace_idx ON public.settlement_import USING btree (workspace_id, channel_account_id);


--
-- Name: shipped_cost_lot_line_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX shipped_cost_lot_line_idx ON public.shipped_cost_lot USING btree (workspace_id, line_id, id);


--
-- Name: wallet_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX wallet_workspace_seq_idx ON public.wallet USING btree (workspace_id, seq);


--
-- Name: webhook_delivery_endpoint_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX webhook_delivery_endpoint_idx ON public.webhook_delivery USING btree (workspace_id, endpoint_id, id DESC);


--
-- Name: webhook_delivery_event_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX webhook_delivery_event_idx ON public.webhook_delivery USING btree (workspace_id, event_id);


--
-- Name: webhook_delivery_workspace_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX webhook_delivery_workspace_idx ON public.webhook_delivery USING btree (workspace_id, id DESC);


--
-- Name: work_order_workspace_seq_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX work_order_workspace_seq_idx ON public.work_order USING btree (workspace_id, seq);


--
-- Name: workspace_session_last_seen_at_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX workspace_session_last_seen_at_idx ON public.workspace_session USING btree (last_seen_at);


--
-- Name: workspace_tax_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX workspace_tax_id_idx ON public.workspace USING btree (tax_id) WHERE (tax_id IS NOT NULL);


--
-- Name: acc_bank_line acc_bank_line_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_bank_line_guard BEFORE DELETE ON public.acc_bank_line FOR EACH ROW EXECUTE FUNCTION public.acc_bank_line_guard();


--
-- Name: acc_bank_line acc_bank_line_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_bank_line_no_truncate BEFORE TRUNCATE ON public.acc_bank_line FOR EACH STATEMENT EXECUTE FUNCTION public.acc_bank_line_guard();


--
-- Name: acc_item_match acc_item_match_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_item_match_guard BEFORE DELETE OR UPDATE ON public.acc_item_match FOR EACH ROW EXECUTE FUNCTION public.acc_item_match_guard();


--
-- Name: acc_item_match acc_item_match_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_item_match_no_truncate BEFORE TRUNCATE ON public.acc_item_match FOR EACH STATEMENT EXECUTE FUNCTION public.acc_item_match_guard();


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_append_only; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_bank_clear_append_only BEFORE DELETE OR UPDATE ON public.acc_payout_bank_clear FOR EACH ROW EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_bank_clear_no_truncate BEFORE TRUNCATE ON public.acc_payout_bank_clear FOR EACH STATEMENT EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_payout_line acc_payout_line_append_only; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_line_append_only BEFORE DELETE OR UPDATE ON public.acc_payout_line FOR EACH ROW EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_payout_line acc_payout_line_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_line_no_truncate BEFORE TRUNCATE ON public.acc_payout_line FOR EACH STATEMENT EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_payout_match acc_payout_match_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_match_guard BEFORE DELETE ON public.acc_payout_match FOR EACH ROW EXECUTE FUNCTION public.acc_payout_match_guard();


--
-- Name: acc_payout_statement acc_payout_statement_append_only; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_statement_append_only BEFORE DELETE OR UPDATE ON public.acc_payout_statement FOR EACH ROW EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_payout_statement acc_payout_statement_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_payout_statement_no_truncate BEFORE TRUNCATE ON public.acc_payout_statement FOR EACH STATEMENT EXECUTE FUNCTION public.acc_payout_append_only();


--
-- Name: acc_posting_log acc_posting_log_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_posting_log_guard BEFORE DELETE ON public.acc_posting_log FOR EACH ROW EXECUTE FUNCTION public.acc_posting_log_guard();


--
-- Name: acc_posting_log acc_posting_log_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_posting_log_no_truncate BEFORE TRUNCATE ON public.acc_posting_log FOR EACH STATEMENT EXECUTE FUNCTION public.acc_posting_log_guard();


--
-- Name: acc_question acc_question_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_question_guard BEFORE DELETE OR UPDATE ON public.acc_question FOR EACH ROW EXECUTE FUNCTION public.acc_question_guard();


--
-- Name: acc_question acc_question_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_question_no_truncate BEFORE TRUNCATE ON public.acc_question FOR EACH STATEMENT EXECUTE FUNCTION public.acc_question_guard();


--
-- Name: acc_voucher acc_voucher_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_voucher_guard BEFORE DELETE OR UPDATE ON public.acc_voucher FOR EACH ROW EXECUTE FUNCTION public.acc_voucher_guard();


--
-- Name: acc_voucher_line acc_voucher_line_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_voucher_line_guard BEFORE INSERT OR DELETE OR UPDATE ON public.acc_voucher_line FOR EACH ROW EXECUTE FUNCTION public.acc_voucher_line_guard();


--
-- Name: acc_voucher_line acc_voucher_line_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_voucher_line_no_truncate BEFORE TRUNCATE ON public.acc_voucher_line FOR EACH STATEMENT EXECUTE FUNCTION public.acc_voucher_line_guard();


--
-- Name: acc_voucher acc_voucher_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER acc_voucher_no_truncate BEFORE TRUNCATE ON public.acc_voucher FOR EACH STATEMENT EXECUTE FUNCTION public.acc_voucher_guard();


--
-- Name: audit_log audit_log_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_immutable BEFORE DELETE OR UPDATE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.audit_log_immutable();


--
-- Name: audit_log audit_log_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log FOR EACH STATEMENT EXECUTE FUNCTION public.audit_log_immutable();


--
-- Name: channel_order_revision channel_order_revision_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER channel_order_revision_guard BEFORE DELETE OR UPDATE ON public.channel_order_revision FOR EACH ROW EXECUTE FUNCTION public.channel_order_revision_guard();


--
-- Name: channel_order_revision channel_order_revision_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER channel_order_revision_no_truncate BEFORE TRUNCATE ON public.channel_order_revision FOR EACH STATEMENT EXECUTE FUNCTION public.channel_order_revision_guard();


--
-- Name: consignment_event consignment_event_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER consignment_event_guard BEFORE DELETE OR UPDATE ON public.consignment_event FOR EACH ROW EXECUTE FUNCTION public.consignment_event_guard();


--
-- Name: consignment_event consignment_event_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER consignment_event_no_truncate BEFORE TRUNCATE ON public.consignment_event FOR EACH STATEMENT EXECUTE FUNCTION public.consignment_event_guard();


--
-- Name: einvoice_allowance einvoice_allowance_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_guard BEFORE UPDATE ON public.einvoice_allowance FOR EACH ROW EXECUTE FUNCTION public.einvoice_allowance_guard();


--
-- Name: einvoice_allowance_line einvoice_allowance_line_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_line_guard BEFORE INSERT OR UPDATE ON public.einvoice_allowance_line FOR EACH ROW EXECUTE FUNCTION public.einvoice_allowance_line_guard();


--
-- Name: einvoice_allowance_line einvoice_allowance_line_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_line_no_delete BEFORE DELETE ON public.einvoice_allowance_line FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_allowance_line einvoice_allowance_line_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_line_no_truncate BEFORE TRUNCATE ON public.einvoice_allowance_line FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_allowance einvoice_allowance_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_no_delete BEFORE DELETE ON public.einvoice_allowance FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_allowance einvoice_allowance_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_allowance_no_truncate BEFORE TRUNCATE ON public.einvoice_allowance FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_channel_mode einvoice_channel_mode_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_channel_mode_guard BEFORE DELETE OR UPDATE ON public.einvoice_channel_mode FOR EACH ROW EXECUTE FUNCTION public.einvoice_channel_mode_guard();


--
-- Name: einvoice_channel_mode einvoice_channel_mode_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_channel_mode_no_truncate BEFORE TRUNCATE ON public.einvoice_channel_mode FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice einvoice_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_guard BEFORE DELETE OR UPDATE ON public.einvoice FOR EACH ROW EXECUTE FUNCTION public.einvoice_guard();


--
-- Name: einvoice_line einvoice_line_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_line_guard BEFORE INSERT OR DELETE OR UPDATE ON public.einvoice_line FOR EACH ROW EXECUTE FUNCTION public.einvoice_line_guard();


--
-- Name: einvoice_line einvoice_line_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_line_no_truncate BEFORE TRUNCATE ON public.einvoice_line FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice einvoice_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_no_truncate BEFORE TRUNCATE ON public.einvoice FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_platform_reminder_no_delete BEFORE DELETE ON public.einvoice_platform_reminder FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_platform_reminder_no_truncate BEFORE TRUNCATE ON public.einvoice_platform_reminder FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_setting einvoice_setting_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_setting_no_delete BEFORE DELETE ON public.einvoice_setting FOR EACH ROW EXECUTE FUNCTION public.einvoice_setting_guard();


--
-- Name: einvoice_setting einvoice_setting_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_setting_no_truncate BEFORE TRUNCATE ON public.einvoice_setting FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_track einvoice_track_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_track_no_delete BEFORE DELETE ON public.einvoice_track FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_track einvoice_track_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_track_no_truncate BEFORE TRUNCATE ON public.einvoice_track FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_trial einvoice_trial_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_trial_no_delete BEFORE DELETE ON public.einvoice_trial FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_trial einvoice_trial_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_trial_no_truncate BEFORE TRUNCATE ON public.einvoice_trial FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_void einvoice_void_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_void_guard BEFORE UPDATE ON public.einvoice_void FOR EACH ROW EXECUTE FUNCTION public.einvoice_void_guard();


--
-- Name: einvoice_void einvoice_void_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_void_no_delete BEFORE DELETE ON public.einvoice_void FOR EACH ROW EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: einvoice_void einvoice_void_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER einvoice_void_no_truncate BEFORE TRUNCATE ON public.einvoice_void FOR EACH STATEMENT EXECUTE FUNCTION public.einvoice_no_delete();


--
-- Name: evt_business_event evt_business_event_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evt_business_event_immutable BEFORE DELETE OR UPDATE ON public.evt_business_event FOR EACH ROW EXECUTE FUNCTION public.evt_business_event_immutable();


--
-- Name: evt_business_event evt_business_event_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evt_business_event_no_truncate BEFORE TRUNCATE ON public.evt_business_event FOR EACH STATEMENT EXECUTE FUNCTION public.evt_business_event_immutable();


--
-- Name: evt_invoice_request evt_invoice_request_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evt_invoice_request_guard BEFORE DELETE OR UPDATE ON public.evt_invoice_request FOR EACH ROW EXECUTE FUNCTION public.evt_invoice_request_guard();


--
-- Name: evt_invoice_request evt_invoice_request_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER evt_invoice_request_no_truncate BEFORE TRUNCATE ON public.evt_invoice_request FOR EACH STATEMENT EXECUTE FUNCTION public.evt_invoice_request_guard();


--
-- Name: integration_credential integration_credential_no_delete; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER integration_credential_no_delete BEFORE DELETE ON public.integration_credential FOR EACH ROW EXECUTE FUNCTION public.integration_credential_no_delete();


--
-- Name: inv_move inv_move_guard; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER inv_move_guard BEFORE DELETE OR UPDATE ON public.inv_move FOR EACH ROW EXECUTE FUNCTION public.inv_move_guard();


--
-- Name: inv_move inv_move_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER inv_move_no_truncate BEFORE TRUNCATE ON public.inv_move FOR EACH STATEMENT EXECUTE FUNCTION public.inv_move_guard();


--
-- Name: acc_account acc_account_company_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account
    ADD CONSTRAINT acc_account_company_id_channel_account_id_fkey FOREIGN KEY (company_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: acc_account acc_account_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account
    ADD CONSTRAINT acc_account_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_account acc_account_company_id_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account
    ADD CONSTRAINT acc_account_company_id_parent_id_fkey FOREIGN KEY (company_id, parent_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_account_role acc_account_role_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account_role
    ADD CONSTRAINT acc_account_role_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_account_role acc_account_role_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_account_role
    ADD CONSTRAINT acc_account_role_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_attachment acc_attachment_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment
    ADD CONSTRAINT acc_attachment_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_attachment_holder acc_attachment_holder_company_id_attachment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment_holder
    ADD CONSTRAINT acc_attachment_holder_company_id_attachment_id_fkey FOREIGN KEY (company_id, attachment_id) REFERENCES public.acc_attachment(company_id, id) ON DELETE CASCADE;


--
-- Name: acc_attachment_link acc_attachment_link_company_id_attachment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_attachment_link
    ADD CONSTRAINT acc_attachment_link_company_id_attachment_id_fkey FOREIGN KEY (company_id, attachment_id) REFERENCES public.acc_attachment(company_id, id);


--
-- Name: acc_balance acc_balance_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_balance
    ADD CONSTRAINT acc_balance_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_balance acc_balance_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_balance
    ADD CONSTRAINT acc_balance_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_bank_account acc_bank_account_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_account
    ADD CONSTRAINT acc_bank_account_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_bank_account acc_bank_account_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_account
    ADD CONSTRAINT acc_bank_account_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_bank_line acc_bank_line_company_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line
    ADD CONSTRAINT acc_bank_line_company_id_bank_account_id_fkey FOREIGN KEY (company_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_bank_line acc_bank_line_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line
    ADD CONSTRAINT acc_bank_line_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_bank_line acc_bank_line_company_id_statement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_line
    ADD CONSTRAINT acc_bank_line_company_id_statement_id_fkey FOREIGN KEY (company_id, statement_id) REFERENCES public.acc_bank_statement(company_id, id);


--
-- Name: acc_bank_statement acc_bank_statement_company_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_statement
    ADD CONSTRAINT acc_bank_statement_company_id_bank_account_id_fkey FOREIGN KEY (company_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_bank_statement acc_bank_statement_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_statement
    ADD CONSTRAINT acc_bank_statement_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_bank_suggestion acc_bank_suggestion_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_suggestion
    ADD CONSTRAINT acc_bank_suggestion_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_bank_suggestion acc_bank_suggestion_company_id_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_bank_suggestion
    ADD CONSTRAINT acc_bank_suggestion_company_id_line_id_fkey FOREIGN KEY (company_id, line_id) REFERENCES public.acc_bank_line(company_id, id);


--
-- Name: acc_channel_settlement acc_channel_settlement_company_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_company_id_channel_account_id_fkey FOREIGN KEY (company_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: acc_channel_settlement acc_channel_settlement_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_channel_settlement acc_channel_settlement_company_id_payout_statement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_company_id_payout_statement_id_fkey FOREIGN KEY (company_id, payout_statement_id) REFERENCES public.acc_payout_statement(company_id, id);


--
-- Name: acc_channel_settlement acc_channel_settlement_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_channel_settlement
    ADD CONSTRAINT acc_channel_settlement_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: acc_check acc_check_company_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_bank_account_id_fkey FOREIGN KEY (company_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_check acc_check_company_id_bounced_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_bounced_voucher_id_fkey FOREIGN KEY (company_id, bounced_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_check acc_check_company_id_cleared_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_cleared_voucher_id_fkey FOREIGN KEY (company_id, cleared_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_check acc_check_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_check acc_check_company_id_payment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_payment_id_fkey FOREIGN KEY (company_id, payment_id) REFERENCES public.acc_payment(workspace_id, id);


--
-- Name: acc_check acc_check_company_id_receipt_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_check
    ADD CONSTRAINT acc_check_company_id_receipt_id_fkey FOREIGN KEY (company_id, receipt_id) REFERENCES public.acc_receipt(workspace_id, id);


--
-- Name: acc_close_ack acc_close_ack_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_close_ack
    ADD CONSTRAINT acc_close_ack_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_company_setting acc_company_setting_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_company_setting
    ADD CONSTRAINT acc_company_setting_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_expense acc_expense_workspace_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense
    ADD CONSTRAINT acc_expense_workspace_id_account_id_fkey FOREIGN KEY (workspace_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_expense acc_expense_workspace_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense
    ADD CONSTRAINT acc_expense_workspace_id_bank_account_id_fkey FOREIGN KEY (workspace_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_expense acc_expense_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_expense
    ADD CONSTRAINT acc_expense_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_fee_input_pending acc_fee_input_pending_company_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_fee_input_pending
    ADD CONSTRAINT acc_fee_input_pending_company_id_channel_account_id_fkey FOREIGN KEY (company_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: acc_fee_input_pending acc_fee_input_pending_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_fee_input_pending
    ADD CONSTRAINT acc_fee_input_pending_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_input_doc acc_input_doc_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_doc
    ADD CONSTRAINT acc_input_doc_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_input_doc acc_input_doc_company_id_original_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_doc
    ADD CONSTRAINT acc_input_doc_company_id_original_doc_id_fkey FOREIGN KEY (company_id, original_doc_id) REFERENCES public.acc_input_doc(company_id, id);


--
-- Name: acc_input_doc_source acc_input_doc_source_company_id_input_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_doc_source
    ADD CONSTRAINT acc_input_doc_source_company_id_input_doc_id_fkey FOREIGN KEY (company_id, input_doc_id) REFERENCES public.acc_input_doc(company_id, id);


--
-- Name: acc_input_import_row acc_input_import_row_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_import_row
    ADD CONSTRAINT acc_input_import_row_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.imp_batch(id);


--
-- Name: acc_input_import_row acc_input_import_row_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_import_row
    ADD CONSTRAINT acc_input_import_row_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_input_import_row acc_input_import_row_company_id_input_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_input_import_row
    ADD CONSTRAINT acc_input_import_row_company_id_input_doc_id_fkey FOREIGN KEY (company_id, input_doc_id) REFERENCES public.acc_input_doc(company_id, id);


--
-- Name: acc_item_match acc_item_match_company_id_credit_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_item_match
    ADD CONSTRAINT acc_item_match_company_id_credit_item_id_fkey FOREIGN KEY (company_id, credit_item_id) REFERENCES public.acc_open_item(company_id, id);


--
-- Name: acc_item_match acc_item_match_company_id_debit_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_item_match
    ADD CONSTRAINT acc_item_match_company_id_debit_item_id_fkey FOREIGN KEY (company_id, debit_item_id) REFERENCES public.acc_open_item(company_id, id);


--
-- Name: acc_item_match acc_item_match_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_item_match
    ADD CONSTRAINT acc_item_match_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_open_item acc_open_item_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_open_item
    ADD CONSTRAINT acc_open_item_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_open_item acc_open_item_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_open_item
    ADD CONSTRAINT acc_open_item_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_open_item acc_open_item_company_id_origin_voucher_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_open_item
    ADD CONSTRAINT acc_open_item_company_id_origin_voucher_line_id_fkey FOREIGN KEY (company_id, origin_voucher_line_id) REFERENCES public.acc_voucher_line(company_id, id);


--
-- Name: acc_opening_draft acc_opening_draft_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_opening_draft
    ADD CONSTRAINT acc_opening_draft_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payment_alloc acc_payment_alloc_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment_alloc
    ADD CONSTRAINT acc_payment_alloc_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.acc_payment(workspace_id, id);


--
-- Name: acc_payment_alloc acc_payment_alloc_workspace_id_open_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment_alloc
    ADD CONSTRAINT acc_payment_alloc_workspace_id_open_item_id_fkey FOREIGN KEY (workspace_id, open_item_id) REFERENCES public.acc_open_item(company_id, id);


--
-- Name: acc_payment acc_payment_workspace_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment
    ADD CONSTRAINT acc_payment_workspace_id_bank_account_id_fkey FOREIGN KEY (workspace_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_payment acc_payment_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payment
    ADD CONSTRAINT acc_payment_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_company_id_bank_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_bank_clear
    ADD CONSTRAINT acc_payout_bank_clear_company_id_bank_line_id_fkey FOREIGN KEY (company_id, bank_line_id) REFERENCES public.acc_bank_line(company_id, id);


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_bank_clear
    ADD CONSTRAINT acc_payout_bank_clear_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payout_bank_clear acc_payout_bank_clear_company_id_statement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_bank_clear
    ADD CONSTRAINT acc_payout_bank_clear_company_id_statement_id_fkey FOREIGN KEY (company_id, statement_id) REFERENCES public.acc_payout_statement(company_id, id);


--
-- Name: acc_payout_line acc_payout_line_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_line
    ADD CONSTRAINT acc_payout_line_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payout_line acc_payout_line_company_id_statement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_line
    ADD CONSTRAINT acc_payout_line_company_id_statement_id_fkey FOREIGN KEY (company_id, statement_id) REFERENCES public.acc_payout_statement(company_id, id);


--
-- Name: acc_payout_match acc_payout_match_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_match
    ADD CONSTRAINT acc_payout_match_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payout_match acc_payout_match_company_id_statement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_match
    ADD CONSTRAINT acc_payout_match_company_id_statement_id_fkey FOREIGN KEY (company_id, statement_id) REFERENCES public.acc_payout_statement(company_id, id);


--
-- Name: acc_payout_statement acc_payout_statement_company_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement
    ADD CONSTRAINT acc_payout_statement_company_id_channel_account_id_fkey FOREIGN KEY (company_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: acc_payout_statement acc_payout_statement_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement
    ADD CONSTRAINT acc_payout_statement_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_payout_statement acc_payout_statement_company_id_supersedes_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_payout_statement
    ADD CONSTRAINT acc_payout_statement_company_id_supersedes_id_fkey FOREIGN KEY (company_id, supersedes_id) REFERENCES public.acc_payout_statement(company_id, id);


--
-- Name: acc_period acc_period_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_period
    ADD CONSTRAINT acc_period_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_posting_log acc_posting_log_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_posting_log
    ADD CONSTRAINT acc_posting_log_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_posting_log acc_posting_log_company_id_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_posting_log
    ADD CONSTRAINT acc_posting_log_company_id_voucher_id_fkey FOREIGN KEY (company_id, voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_posting_log acc_posting_log_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_posting_log
    ADD CONSTRAINT acc_posting_log_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.evt_business_event(id);


--
-- Name: acc_question acc_question_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_question
    ADD CONSTRAINT acc_question_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_question acc_question_company_id_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_question
    ADD CONSTRAINT acc_question_company_id_parent_id_fkey FOREIGN KEY (company_id, parent_id) REFERENCES public.acc_question(company_id, id);


--
-- Name: acc_receipt_alloc acc_receipt_alloc_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt_alloc
    ADD CONSTRAINT acc_receipt_alloc_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.acc_receipt(workspace_id, id);


--
-- Name: acc_receipt_alloc acc_receipt_alloc_workspace_id_open_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt_alloc
    ADD CONSTRAINT acc_receipt_alloc_workspace_id_open_item_id_fkey FOREIGN KEY (workspace_id, open_item_id) REFERENCES public.acc_open_item(company_id, id);


--
-- Name: acc_receipt acc_receipt_workspace_id_bank_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt
    ADD CONSTRAINT acc_receipt_workspace_id_bank_account_id_fkey FOREIGN KEY (workspace_id, bank_account_id) REFERENCES public.acc_bank_account(company_id, id);


--
-- Name: acc_receipt acc_receipt_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_receipt
    ADD CONSTRAINT acc_receipt_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_recurring acc_recurring_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring
    ADD CONSTRAINT acc_recurring_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_recurring acc_recurring_company_id_source_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring
    ADD CONSTRAINT acc_recurring_company_id_source_voucher_id_fkey FOREIGN KEY (company_id, source_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_recurring_run acc_recurring_run_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring_run
    ADD CONSTRAINT acc_recurring_run_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_recurring_run acc_recurring_run_company_id_recurring_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring_run
    ADD CONSTRAINT acc_recurring_run_company_id_recurring_id_fkey FOREIGN KEY (company_id, recurring_id) REFERENCES public.acc_recurring(company_id, id);


--
-- Name: acc_recurring_run acc_recurring_run_company_id_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_recurring_run
    ADD CONSTRAINT acc_recurring_run_company_id_voucher_id_fkey FOREIGN KEY (company_id, voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_settlement_item acc_settlement_item_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement_item
    ADD CONSTRAINT acc_settlement_item_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.acc_settlement(workspace_id, id);


--
-- Name: acc_settlement_item acc_settlement_item_workspace_id_open_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement_item
    ADD CONSTRAINT acc_settlement_item_workspace_id_open_item_id_fkey FOREIGN KEY (workspace_id, open_item_id) REFERENCES public.acc_open_item(company_id, id);


--
-- Name: acc_settlement acc_settlement_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_settlement
    ADD CONSTRAINT acc_settlement_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_vat_period acc_vat_period_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_vat_period
    ADD CONSTRAINT acc_vat_period_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_voucher acc_voucher_company_id_correction_of_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_company_id_correction_of_voucher_id_fkey FOREIGN KEY (company_id, correction_of_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_voucher acc_voucher_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_voucher acc_voucher_company_id_reversed_by_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_company_id_reversed_by_voucher_id_fkey FOREIGN KEY (company_id, reversed_by_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_voucher acc_voucher_company_id_reverses_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher
    ADD CONSTRAINT acc_voucher_company_id_reverses_voucher_id_fkey FOREIGN KEY (company_id, reverses_voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_voucher_line acc_voucher_line_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher_line
    ADD CONSTRAINT acc_voucher_line_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.acc_account(company_id, id);


--
-- Name: acc_voucher_line acc_voucher_line_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher_line
    ADD CONSTRAINT acc_voucher_line_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: acc_voucher_line acc_voucher_line_company_id_voucher_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_voucher_line
    ADD CONSTRAINT acc_voucher_line_company_id_voucher_id_fkey FOREIGN KEY (company_id, voucher_id) REFERENCES public.acc_voucher(company_id, id);


--
-- Name: acc_year acc_year_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acc_year
    ADD CONSTRAINT acc_year_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_attendance adm_attendance_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_attendance
    ADD CONSTRAINT adm_attendance_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_attendance adm_attendance_workspace_id_staff_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_attendance
    ADD CONSTRAINT adm_attendance_workspace_id_staff_id_fkey FOREIGN KEY (workspace_id, staff_id) REFERENCES public.adm_staff(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_attendance adm_attendance_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_attendance
    ADD CONSTRAINT adm_attendance_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_change adm_change_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_change
    ADD CONSTRAINT adm_change_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_equipment adm_equipment_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_equipment
    ADD CONSTRAINT adm_equipment_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_equipment adm_equipment_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_equipment
    ADD CONSTRAINT adm_equipment_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_notice adm_notice_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_notice
    ADD CONSTRAINT adm_notice_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_notice adm_notice_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_notice
    ADD CONSTRAINT adm_notice_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_request_transition adm_request_transition_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request_transition
    ADD CONSTRAINT adm_request_transition_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_request_transition adm_request_transition_workspace_id_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request_transition
    ADD CONSTRAINT adm_request_transition_workspace_id_request_id_fkey FOREIGN KEY (workspace_id, request_id) REFERENCES public.adm_request(workspace_id, id) ON DELETE CASCADE;


--
-- Name: adm_request adm_request_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request
    ADD CONSTRAINT adm_request_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_request adm_request_workspace_id_staff_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request
    ADD CONSTRAINT adm_request_workspace_id_staff_id_fkey FOREIGN KEY (workspace_id, staff_id) REFERENCES public.adm_staff(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_request adm_request_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_request
    ADD CONSTRAINT adm_request_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_reservation adm_reservation_workspace_id_equipment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_reservation
    ADD CONSTRAINT adm_reservation_workspace_id_equipment_id_fkey FOREIGN KEY (workspace_id, equipment_id) REFERENCES public.adm_equipment(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_reservation adm_reservation_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_reservation
    ADD CONSTRAINT adm_reservation_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_reservation adm_reservation_workspace_id_staff_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_reservation
    ADD CONSTRAINT adm_reservation_workspace_id_staff_id_fkey FOREIGN KEY (workspace_id, staff_id) REFERENCES public.adm_staff(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_shift adm_shift_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_shift
    ADD CONSTRAINT adm_shift_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_shift adm_shift_workspace_id_staff_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_shift
    ADD CONSTRAINT adm_shift_workspace_id_staff_id_fkey FOREIGN KEY (workspace_id, staff_id) REFERENCES public.adm_staff(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_shift adm_shift_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_shift
    ADD CONSTRAINT adm_shift_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_staff adm_staff_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_staff
    ADD CONSTRAINT adm_staff_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_staff adm_staff_workspace_id_unit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_staff
    ADD CONSTRAINT adm_staff_workspace_id_unit_id_fkey FOREIGN KEY (workspace_id, unit_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: adm_unit adm_unit_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_unit
    ADD CONSTRAINT adm_unit_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: adm_unit adm_unit_workspace_id_parent_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.adm_unit
    ADD CONSTRAINT adm_unit_workspace_id_parent_id_fkey FOREIGN KEY (workspace_id, parent_id) REFERENCES public.adm_unit(workspace_id, id) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: api_key api_key_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: api_key api_key_revoked_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_revoked_by_fkey FOREIGN KEY (revoked_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: api_key api_key_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: api_key api_key_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.api_key
    ADD CONSTRAINT api_key_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: auth_session auth_session_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_session
    ADD CONSTRAINT auth_session_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: auth_token auth_token_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_token
    ADD CONSTRAINT auth_token_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: bg_job bg_job_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bg_job
    ADD CONSTRAINT bg_job_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: bom_component bom_component_workspace_id_bom_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom_component
    ADD CONSTRAINT bom_component_workspace_id_bom_id_fkey FOREIGN KEY (workspace_id, bom_id) REFERENCES public.bom(workspace_id, id) ON DELETE CASCADE;


--
-- Name: bom_component bom_component_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom_component
    ADD CONSTRAINT bom_component_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: bom bom_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bom
    ADD CONSTRAINT bom_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: channel_connection channel_connection_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_connection
    ADD CONSTRAINT channel_connection_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: channel_connection channel_connection_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_connection
    ADD CONSTRAINT channel_connection_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: channel_import_order channel_import_order_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_order
    ADD CONSTRAINT channel_import_order_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.channel_import_progress(batch_id);


--
-- Name: channel_import_progress channel_import_progress_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_progress
    ADD CONSTRAINT channel_import_progress_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.imp_batch(id);


--
-- Name: channel_import_progress channel_import_progress_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_progress
    ADD CONSTRAINT channel_import_progress_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: channel_import_progress channel_import_progress_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_import_progress
    ADD CONSTRAINT channel_import_progress_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: channel_order_revision channel_order_revision_workspace_id_channel_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order_revision
    ADD CONSTRAINT channel_order_revision_workspace_id_channel_order_id_fkey FOREIGN KEY (workspace_id, channel_order_id) REFERENCES public.channel_order(workspace_id, id);


--
-- Name: channel_order channel_order_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order
    ADD CONSTRAINT channel_order_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: channel_order channel_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order
    ADD CONSTRAINT channel_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: channel_order channel_order_workspace_id_sales_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.channel_order
    ADD CONSTRAINT channel_order_workspace_id_sales_order_id_fkey FOREIGN KEY (workspace_id, sales_order_id) REFERENCES public.sal_order(workspace_id, id);


--
-- Name: consignment_event consignment_event_workspace_id_consignment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment_event
    ADD CONSTRAINT consignment_event_workspace_id_consignment_id_fkey FOREIGN KEY (workspace_id, consignment_id) REFERENCES public.consignment(workspace_id, id);


--
-- Name: consignment consignment_workspace_id_channel_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_workspace_id_channel_order_id_fkey FOREIGN KEY (workspace_id, channel_order_id) REFERENCES public.channel_order(workspace_id, id);


--
-- Name: consignment consignment_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: consignment consignment_workspace_id_logistics_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_workspace_id_logistics_account_id_fkey FOREIGN KEY (workspace_id, logistics_account_id) REFERENCES public.logistics_account(workspace_id, id);


--
-- Name: consignment consignment_workspace_id_sales_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_workspace_id_sales_order_id_fkey FOREIGN KEY (workspace_id, sales_order_id) REFERENCES public.sal_order(workspace_id, id);


--
-- Name: consignment consignment_workspace_id_shipment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consignment
    ADD CONSTRAINT consignment_workspace_id_shipment_id_fkey FOREIGN KEY (workspace_id, shipment_id) REFERENCES public.sal_shipment(workspace_id, id);


--
-- Name: consumed_material_lot consumed_material_lot_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consumed_material_lot
    ADD CONSTRAINT consumed_material_lot_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: consumed_material_lot consumed_material_lot_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.consumed_material_lot
    ADD CONSTRAINT consumed_material_lot_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.work_order(workspace_id, id) ON DELETE CASCADE;


--
-- Name: crm_record crm_record_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.crm_record
    ADD CONSTRAINT crm_record_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: cst_item_cost cst_item_cost_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_item_cost
    ADD CONSTRAINT cst_item_cost_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: cst_item_cost cst_item_cost_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_item_cost
    ADD CONSTRAINT cst_item_cost_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: cst_item_cost cst_item_cost_workspace_id_yyyymm_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_item_cost
    ADD CONSTRAINT cst_item_cost_workspace_id_yyyymm_fkey FOREIGN KEY (workspace_id, yyyymm) REFERENCES public.cst_period(workspace_id, yyyymm) ON DELETE CASCADE;


--
-- Name: cst_period cst_period_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_period
    ADD CONSTRAINT cst_period_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: cst_wo_cost cst_wo_cost_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_wo_cost
    ADD CONSTRAINT cst_wo_cost_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: cst_wo_cost cst_wo_cost_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_wo_cost
    ADD CONSTRAINT cst_wo_cost_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.mfg_work_order(workspace_id, id);


--
-- Name: cst_wo_cost cst_wo_cost_workspace_id_yyyymm_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cst_wo_cost
    ADD CONSTRAINT cst_wo_cost_workspace_id_yyyymm_fkey FOREIGN KEY (workspace_id, yyyymm) REFERENCES public.cst_period(workspace_id, yyyymm) ON DELETE CASCADE;


--
-- Name: cvs_map_session cvs_map_session_workspace_id_api_key_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cvs_map_session
    ADD CONSTRAINT cvs_map_session_workspace_id_api_key_id_fkey FOREIGN KEY (workspace_id, api_key_id) REFERENCES public.api_key(workspace_id, id) ON DELETE CASCADE;


--
-- Name: cvs_map_session cvs_map_session_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cvs_map_session
    ADD CONSTRAINT cvs_map_session_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: cvs_map_session cvs_map_session_workspace_id_logistics_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cvs_map_session
    ADD CONSTRAINT cvs_map_session_workspace_id_logistics_account_id_fkey FOREIGN KEY (workspace_id, logistics_account_id) REFERENCES public.logistics_account(workspace_id, id);


--
-- Name: deal_followup deal_followup_workspace_id_deal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.deal_followup
    ADD CONSTRAINT deal_followup_workspace_id_deal_id_fkey FOREIGN KEY (workspace_id, deal_id) REFERENCES public.crm_record(workspace_id, id) ON DELETE CASCADE;


--
-- Name: deal_followup deal_followup_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.deal_followup
    ADD CONSTRAINT deal_followup_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: dev_sandbox_cvs_session dev_sandbox_cvs_session_workspace_id_api_key_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_cvs_session
    ADD CONSTRAINT dev_sandbox_cvs_session_workspace_id_api_key_id_fkey FOREIGN KEY (workspace_id, api_key_id) REFERENCES public.api_key(workspace_id, id) ON DELETE CASCADE;


--
-- Name: dev_sandbox_cvs_session dev_sandbox_cvs_session_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_cvs_session
    ADD CONSTRAINT dev_sandbox_cvs_session_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: dev_sandbox_order dev_sandbox_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dev_sandbox_order
    ADD CONSTRAINT dev_sandbox_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: doc_sequence doc_sequence_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.doc_sequence
    ADD CONSTRAINT doc_sequence_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: einvoice_allowance einvoice_allowance_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance
    ADD CONSTRAINT einvoice_allowance_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_allowance einvoice_allowance_invoice_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance
    ADD CONSTRAINT einvoice_allowance_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice_allowance_line einvoice_allowance_line_allowance_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance_line
    ADD CONSTRAINT einvoice_allowance_line_allowance_id_fkey FOREIGN KEY (allowance_id) REFERENCES public.einvoice_allowance(id);


--
-- Name: einvoice_allowance einvoice_allowance_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_allowance
    ADD CONSTRAINT einvoice_allowance_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: einvoice_channel_mode einvoice_channel_mode_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_channel_mode
    ADD CONSTRAINT einvoice_channel_mode_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice einvoice_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice
    ADD CONSTRAINT einvoice_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_line einvoice_line_invoice_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_line
    ADD CONSTRAINT einvoice_line_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_platform_reminder
    ADD CONSTRAINT einvoice_platform_reminder_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_invoice_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_platform_reminder
    ADD CONSTRAINT einvoice_platform_reminder_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice_platform_reminder einvoice_platform_reminder_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_platform_reminder
    ADD CONSTRAINT einvoice_platform_reminder_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: einvoice_reconcile_run einvoice_reconcile_run_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_reconcile_run
    ADD CONSTRAINT einvoice_reconcile_run_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: einvoice einvoice_reissued_from_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice
    ADD CONSTRAINT einvoice_reissued_from_id_fkey FOREIGN KEY (reissued_from_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice einvoice_reissued_to_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice
    ADD CONSTRAINT einvoice_reissued_to_id_fkey FOREIGN KEY (reissued_to_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice einvoice_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice
    ADD CONSTRAINT einvoice_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: einvoice_setting einvoice_setting_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_setting
    ADD CONSTRAINT einvoice_setting_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: einvoice_track einvoice_track_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_track
    ADD CONSTRAINT einvoice_track_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_trial einvoice_trial_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_trial
    ADD CONSTRAINT einvoice_trial_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_void einvoice_void_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_void
    ADD CONSTRAINT einvoice_void_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: einvoice_void einvoice_void_invoice_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_void
    ADD CONSTRAINT einvoice_void_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.einvoice(id);


--
-- Name: einvoice_void einvoice_void_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.einvoice_void
    ADD CONSTRAINT einvoice_void_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: engagement_assignment engagement_assignment_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_assignment
    ADD CONSTRAINT engagement_assignment_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: engagement_assignment engagement_assignment_engagement_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_assignment
    ADD CONSTRAINT engagement_assignment_engagement_id_fkey FOREIGN KEY (engagement_id) REFERENCES public.engagement(id) ON DELETE CASCADE;


--
-- Name: engagement engagement_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement
    ADD CONSTRAINT engagement_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: engagement engagement_firm_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement
    ADD CONSTRAINT engagement_firm_id_fkey FOREIGN KEY (firm_id) REFERENCES public.firm(id) ON DELETE CASCADE;


--
-- Name: engagement_invite engagement_invite_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_invite
    ADD CONSTRAINT engagement_invite_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: engagement_invite engagement_invite_firm_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_invite
    ADD CONSTRAINT engagement_invite_firm_id_fkey FOREIGN KEY (firm_id) REFERENCES public.firm(id) ON DELETE CASCADE;


--
-- Name: engagement engagement_invite_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement
    ADD CONSTRAINT engagement_invite_id_fkey FOREIGN KEY (invite_id) REFERENCES public.engagement_invite(id) ON DELETE SET NULL;


--
-- Name: engagement_invite engagement_invite_invited_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement_invite
    ADD CONSTRAINT engagement_invite_invited_by_fkey FOREIGN KEY (invited_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: engagement engagement_invited_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.engagement
    ADD CONSTRAINT engagement_invited_by_fkey FOREIGN KEY (invited_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: erp_company_setting erp_company_setting_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.erp_company_setting
    ADD CONSTRAINT erp_company_setting_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: evt_business_event evt_business_event_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_business_event
    ADD CONSTRAINT evt_business_event_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: evt_business_event evt_business_event_reverses_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_business_event
    ADD CONSTRAINT evt_business_event_reverses_event_id_fkey FOREIGN KEY (reverses_event_id) REFERENCES public.evt_business_event(id);


--
-- Name: evt_company_seq evt_company_seq_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_company_seq
    ADD CONSTRAINT evt_company_seq_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: evt_consumer_cursor evt_consumer_cursor_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_cursor
    ADD CONSTRAINT evt_consumer_cursor_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: evt_consumer_failure evt_consumer_failure_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_failure
    ADD CONSTRAINT evt_consumer_failure_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: evt_consumer_failure evt_consumer_failure_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_consumer_failure
    ADD CONSTRAINT evt_consumer_failure_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.evt_business_event(id);


--
-- Name: evt_invoice_request evt_invoice_request_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_invoice_request
    ADD CONSTRAINT evt_invoice_request_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id);


--
-- Name: evt_invoice_request evt_invoice_request_original_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.evt_invoice_request
    ADD CONSTRAINT evt_invoice_request_original_request_id_fkey FOREIGN KEY (original_request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: firm firm_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm
    ADD CONSTRAINT firm_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: firm_invitation firm_invitation_accepted_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_invitation
    ADD CONSTRAINT firm_invitation_accepted_by_fkey FOREIGN KEY (accepted_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: firm_invitation firm_invitation_firm_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_invitation
    ADD CONSTRAINT firm_invitation_firm_id_fkey FOREIGN KEY (firm_id) REFERENCES public.firm(id) ON DELETE CASCADE;


--
-- Name: firm_invitation firm_invitation_invited_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_invitation
    ADD CONSTRAINT firm_invitation_invited_by_fkey FOREIGN KEY (invited_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: firm_member firm_member_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_member
    ADD CONSTRAINT firm_member_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: firm_member firm_member_firm_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.firm_member
    ADD CONSTRAINT firm_member_firm_id_fkey FOREIGN KEY (firm_id) REFERENCES public.firm(id) ON DELETE CASCADE;


--
-- Name: guide_state guide_state_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.guide_state
    ADD CONSTRAINT guide_state_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: history history_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.history
    ADD CONSTRAINT history_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: imp_batch imp_batch_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_batch
    ADD CONSTRAINT imp_batch_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: imp_format imp_format_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_format
    ADD CONSTRAINT imp_format_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: imp_row imp_row_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.imp_row
    ADD CONSTRAINT imp_row_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.imp_batch(id) ON DELETE CASCADE;


--
-- Name: inbound_event inbound_event_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_event
    ADD CONSTRAINT inbound_event_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: integration_credential integration_credential_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.integration_credential
    ADD CONSTRAINT integration_credential_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_adjust_line inv_adjust_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust_line
    ADD CONSTRAINT inv_adjust_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.inv_adjust(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_adjust_line inv_adjust_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust_line
    ADD CONSTRAINT inv_adjust_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: inv_adjust_line inv_adjust_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust_line
    ADD CONSTRAINT inv_adjust_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: inv_adjust_line inv_adjust_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust_line
    ADD CONSTRAINT inv_adjust_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_adjust inv_adjust_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust
    ADD CONSTRAINT inv_adjust_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_adjust inv_adjust_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_adjust
    ADD CONSTRAINT inv_adjust_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_balance inv_balance_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_balance
    ADD CONSTRAINT inv_balance_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_balance inv_balance_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_balance
    ADD CONSTRAINT inv_balance_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_balance inv_balance_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_balance
    ADD CONSTRAINT inv_balance_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_bundle_line inv_bundle_line_workspace_id_bundle_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_bundle_line
    ADD CONSTRAINT inv_bundle_line_workspace_id_bundle_item_id_fkey FOREIGN KEY (workspace_id, bundle_item_id) REFERENCES public.inv_item(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_bundle_line inv_bundle_line_workspace_id_component_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_bundle_line
    ADD CONSTRAINT inv_bundle_line_workspace_id_component_item_id_fkey FOREIGN KEY (workspace_id, component_item_id) REFERENCES public.inv_item(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_bundle_line inv_bundle_line_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_bundle_line
    ADD CONSTRAINT inv_bundle_line_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_count_line inv_count_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count_line
    ADD CONSTRAINT inv_count_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.inv_count(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_count_line inv_count_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count_line
    ADD CONSTRAINT inv_count_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: inv_count_line inv_count_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count_line
    ADD CONSTRAINT inv_count_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: inv_count inv_count_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count
    ADD CONSTRAINT inv_count_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_count inv_count_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_count
    ADD CONSTRAINT inv_count_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_item inv_item_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_item
    ADD CONSTRAINT inv_item_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_lot inv_lot_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_lot
    ADD CONSTRAINT inv_lot_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_lot inv_lot_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_lot
    ADD CONSTRAINT inv_lot_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_move inv_move_reverses_move_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_reverses_move_id_fkey FOREIGN KEY (reverses_move_id) REFERENCES public.inv_move(id);


--
-- Name: inv_move inv_move_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: inv_move inv_move_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: inv_move inv_move_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: inv_move inv_move_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_move
    ADD CONSTRAINT inv_move_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_opening_line inv_opening_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening_line
    ADD CONSTRAINT inv_opening_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.inv_opening(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_opening_line inv_opening_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening_line
    ADD CONSTRAINT inv_opening_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: inv_opening_line inv_opening_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening_line
    ADD CONSTRAINT inv_opening_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_opening inv_opening_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_opening
    ADD CONSTRAINT inv_opening_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_transfer_line inv_transfer_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer_line
    ADD CONSTRAINT inv_transfer_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.inv_transfer(workspace_id, id) ON DELETE CASCADE;


--
-- Name: inv_transfer_line inv_transfer_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer_line
    ADD CONSTRAINT inv_transfer_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: inv_transfer_line inv_transfer_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer_line
    ADD CONSTRAINT inv_transfer_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: inv_transfer inv_transfer_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer
    ADD CONSTRAINT inv_transfer_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: inv_transfer inv_transfer_workspace_id_from_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer
    ADD CONSTRAINT inv_transfer_workspace_id_from_warehouse_id_fkey FOREIGN KEY (workspace_id, from_warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_transfer inv_transfer_workspace_id_to_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_transfer
    ADD CONSTRAINT inv_transfer_workspace_id_to_warehouse_id_fkey FOREIGN KEY (workspace_id, to_warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: inv_warehouse inv_warehouse_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inv_warehouse
    ADD CONSTRAINT inv_warehouse_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: invitation invitation_accepted_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.invitation
    ADD CONSTRAINT invitation_accepted_by_fkey FOREIGN KEY (accepted_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: invitation invitation_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.invitation
    ADD CONSTRAINT invitation_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: invitation invitation_invited_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.invitation
    ADD CONSTRAINT invitation_invited_by_fkey FOREIGN KEY (invited_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: known_device known_device_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.known_device
    ADD CONSTRAINT known_device_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: learning_checkpoint learning_checkpoint_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_checkpoint
    ADD CONSTRAINT learning_checkpoint_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: learning_checkpoint learning_checkpoint_workspace_id_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_checkpoint
    ADD CONSTRAINT learning_checkpoint_workspace_id_session_id_fkey FOREIGN KEY (workspace_id, session_id) REFERENCES public.learning_session(workspace_id, id) ON DELETE CASCADE;


--
-- Name: learning_session learning_session_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.learning_session
    ADD CONSTRAINT learning_session_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: ledger_entry ledger_entry_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger_entry
    ADD CONSTRAINT ledger_entry_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: ledger_entry ledger_entry_workspace_id_ledger_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger_entry
    ADD CONSTRAINT ledger_entry_workspace_id_ledger_id_fkey FOREIGN KEY (workspace_id, ledger_id) REFERENCES public.ledger(workspace_id, id) ON DELETE CASCADE;


--
-- Name: ledger_entry ledger_entry_workspace_id_wallet_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger_entry
    ADD CONSTRAINT ledger_entry_workspace_id_wallet_id_fkey FOREIGN KEY (workspace_id, wallet_id) REFERENCES public.wallet(workspace_id, id) ON DELETE CASCADE;


--
-- Name: ledger ledger_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: logistics_account logistics_account_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.logistics_account
    ADD CONSTRAINT logistics_account_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: membership membership_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.membership
    ADD CONSTRAINT membership_account_id_fkey FOREIGN KEY (account_id) REFERENCES public.account(id) ON DELETE CASCADE;


--
-- Name: membership membership_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.membership
    ADD CONSTRAINT membership_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: membership_role membership_role_company_id_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.membership_role
    ADD CONSTRAINT membership_role_company_id_account_id_fkey FOREIGN KEY (company_id, account_id) REFERENCES public.membership(company_id, account_id) ON DELETE CASCADE;


--
-- Name: mfg_bom_line mfg_bom_line_workspace_id_bom_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom_line
    ADD CONSTRAINT mfg_bom_line_workspace_id_bom_id_fkey FOREIGN KEY (workspace_id, bom_id) REFERENCES public.mfg_bom(workspace_id, id) ON DELETE CASCADE;


--
-- Name: mfg_bom_line mfg_bom_line_workspace_id_component_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom_line
    ADD CONSTRAINT mfg_bom_line_workspace_id_component_item_id_fkey FOREIGN KEY (workspace_id, component_item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_bom mfg_bom_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom
    ADD CONSTRAINT mfg_bom_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_bom mfg_bom_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_bom
    ADD CONSTRAINT mfg_bom_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_fg_receipt mfg_fg_receipt_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_fg_receipt mfg_fg_receipt_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: mfg_fg_receipt mfg_fg_receipt_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: mfg_fg_receipt mfg_fg_receipt_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_fg_receipt
    ADD CONSTRAINT mfg_fg_receipt_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.mfg_work_order(workspace_id, id);


--
-- Name: mfg_issue_line mfg_issue_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue_line
    ADD CONSTRAINT mfg_issue_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.mfg_issue(workspace_id, id) ON DELETE CASCADE;


--
-- Name: mfg_issue_line mfg_issue_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue_line
    ADD CONSTRAINT mfg_issue_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_issue_line mfg_issue_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue_line
    ADD CONSTRAINT mfg_issue_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: mfg_issue_line mfg_issue_line_workspace_id_wo_material_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue_line
    ADD CONSTRAINT mfg_issue_line_workspace_id_wo_material_id_fkey FOREIGN KEY (workspace_id, wo_material_id) REFERENCES public.mfg_wo_material(workspace_id, id);


--
-- Name: mfg_issue mfg_issue_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue
    ADD CONSTRAINT mfg_issue_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_issue mfg_issue_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue
    ADD CONSTRAINT mfg_issue_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: mfg_issue mfg_issue_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_issue
    ADD CONSTRAINT mfg_issue_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.mfg_work_order(workspace_id, id);


--
-- Name: mfg_material_return_line mfg_material_return_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return_line
    ADD CONSTRAINT mfg_material_return_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.mfg_material_return(workspace_id, id) ON DELETE CASCADE;


--
-- Name: mfg_material_return_line mfg_material_return_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return_line
    ADD CONSTRAINT mfg_material_return_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_material_return_line mfg_material_return_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return_line
    ADD CONSTRAINT mfg_material_return_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: mfg_material_return_line mfg_material_return_line_workspace_id_wo_material_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return_line
    ADD CONSTRAINT mfg_material_return_line_workspace_id_wo_material_id_fkey FOREIGN KEY (workspace_id, wo_material_id) REFERENCES public.mfg_wo_material(workspace_id, id);


--
-- Name: mfg_material_return mfg_material_return_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return
    ADD CONSTRAINT mfg_material_return_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_material_return mfg_material_return_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return
    ADD CONSTRAINT mfg_material_return_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: mfg_material_return mfg_material_return_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_material_return
    ADD CONSTRAINT mfg_material_return_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.mfg_work_order(workspace_id, id);


--
-- Name: mfg_mrp_line mfg_mrp_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_line
    ADD CONSTRAINT mfg_mrp_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_mrp_line mfg_mrp_line_workspace_id_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_line
    ADD CONSTRAINT mfg_mrp_line_workspace_id_run_id_fkey FOREIGN KEY (workspace_id, run_id) REFERENCES public.mfg_mrp_run(workspace_id, id) ON DELETE CASCADE;


--
-- Name: mfg_mrp_line mfg_mrp_line_workspace_id_supplier_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_line
    ADD CONSTRAINT mfg_mrp_line_workspace_id_supplier_id_fkey FOREIGN KEY (workspace_id, supplier_id) REFERENCES public.crm_record(workspace_id, id);


--
-- Name: mfg_mrp_run mfg_mrp_run_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_mrp_run
    ADD CONSTRAINT mfg_mrp_run_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_wo_material mfg_wo_material_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_wo_material
    ADD CONSTRAINT mfg_wo_material_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: mfg_wo_material mfg_wo_material_workspace_id_work_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_wo_material
    ADD CONSTRAINT mfg_wo_material_workspace_id_work_order_id_fkey FOREIGN KEY (workspace_id, work_order_id) REFERENCES public.mfg_work_order(workspace_id, id) ON DELETE CASCADE;


--
-- Name: mfg_work_order mfg_work_order_workspace_id_bom_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_bom_id_fkey FOREIGN KEY (workspace_id, bom_id) REFERENCES public.mfg_bom(workspace_id, id);


--
-- Name: mfg_work_order mfg_work_order_workspace_id_fg_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_fg_warehouse_id_fkey FOREIGN KEY (workspace_id, fg_warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: mfg_work_order mfg_work_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: mfg_work_order mfg_work_order_workspace_id_issue_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_issue_warehouse_id_fkey FOREIGN KEY (workspace_id, issue_warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: mfg_work_order mfg_work_order_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.mfg_work_order
    ADD CONSTRAINT mfg_work_order_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: order_line order_line_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_line
    ADD CONSTRAINT order_line_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: order_line order_line_workspace_id_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_line
    ADD CONSTRAINT order_line_workspace_id_order_id_fkey FOREIGN KEY (workspace_id, order_id) REFERENCES public.sales_order(workspace_id, id) ON DELETE CASCADE;


--
-- Name: order_line order_line_workspace_id_product_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_line
    ADD CONSTRAINT order_line_workspace_id_product_id_fkey FOREIGN KEY (workspace_id, product_id) REFERENCES public.product(workspace_id, id) ON DELETE CASCADE;


--
-- Name: outbound_event outbound_event_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.outbound_event
    ADD CONSTRAINT outbound_event_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: party_bank_account party_bank_account_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_bank_account
    ADD CONSTRAINT party_bank_account_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: party_bank_account party_bank_account_company_id_party_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_bank_account
    ADD CONSTRAINT party_bank_account_company_id_party_id_fkey FOREIGN KEY (company_id, party_id) REFERENCES public.party_trade_profile(company_id, party_id) ON DELETE CASCADE;


--
-- Name: party_trade_profile party_trade_profile_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.party_trade_profile
    ADD CONSTRAINT party_trade_profile_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: product_lot product_lot_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product_lot
    ADD CONSTRAINT product_lot_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: product_lot product_lot_workspace_id_product_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product_lot
    ADD CONSTRAINT product_lot_workspace_id_product_id_fkey FOREIGN KEY (workspace_id, product_id) REFERENCES public.product(workspace_id, id) ON DELETE CASCADE;


--
-- Name: product product_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.product
    ADD CONSTRAINT product_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: pur_order_line pur_order_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order_line
    ADD CONSTRAINT pur_order_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.pur_order(workspace_id, id) ON DELETE CASCADE;


--
-- Name: pur_order_line pur_order_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order_line
    ADD CONSTRAINT pur_order_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: pur_order_line pur_order_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order_line
    ADD CONSTRAINT pur_order_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: pur_order pur_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order
    ADD CONSTRAINT pur_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: pur_order pur_order_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_order
    ADD CONSTRAINT pur_order_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: pur_receipt_line pur_receipt_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt_line
    ADD CONSTRAINT pur_receipt_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.pur_receipt(workspace_id, id) ON DELETE CASCADE;


--
-- Name: pur_receipt_line pur_receipt_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt_line
    ADD CONSTRAINT pur_receipt_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: pur_receipt_line pur_receipt_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt_line
    ADD CONSTRAINT pur_receipt_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: pur_receipt_line pur_receipt_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt_line
    ADD CONSTRAINT pur_receipt_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: pur_receipt pur_receipt_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt
    ADD CONSTRAINT pur_receipt_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: pur_receipt pur_receipt_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_receipt
    ADD CONSTRAINT pur_receipt_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: pur_return_line pur_return_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.pur_return(workspace_id, id) ON DELETE CASCADE;


--
-- Name: pur_return_line pur_return_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: pur_return_line pur_return_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: pur_return_line pur_return_line_workspace_id_receipt_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_workspace_id_receipt_line_id_fkey FOREIGN KEY (workspace_id, receipt_line_id) REFERENCES public.pur_receipt_line(workspace_id, id);


--
-- Name: pur_return_line pur_return_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return_line
    ADD CONSTRAINT pur_return_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: pur_return pur_return_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return
    ADD CONSTRAINT pur_return_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: pur_return pur_return_workspace_id_receipt_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.pur_return
    ADD CONSTRAINT pur_return_workspace_id_receipt_id_fkey FOREIGN KEY (workspace_id, receipt_id) REFERENCES public.pur_receipt(workspace_id, id);


--
-- Name: purchase purchase_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.purchase
    ADD CONSTRAINT purchase_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: purchase purchase_workspace_id_product_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.purchase
    ADD CONSTRAINT purchase_workspace_id_product_id_fkey FOREIGN KEY (workspace_id, product_id) REFERENCES public.product(workspace_id, id) ON DELETE CASCADE;


--
-- Name: quote quote_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.quote
    ADD CONSTRAINT quote_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: receipt receipt_api_key_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt
    ADD CONSTRAINT receipt_api_key_fkey FOREIGN KEY (company_id, api_key_id) REFERENCES public.api_key(workspace_id, id) ON DELETE CASCADE;


--
-- Name: receipt receipt_auth_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt
    ADD CONSTRAINT receipt_auth_session_id_fkey FOREIGN KEY (auth_session_id) REFERENCES public.auth_session(id) ON DELETE CASCADE;


--
-- Name: receipt receipt_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt
    ADD CONSTRAINT receipt_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: receipt receipt_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.receipt
    ADD CONSTRAINT receipt_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.workspace_session(id) ON DELETE CASCADE;


--
-- Name: rtl_member rtl_member_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_member
    ADD CONSTRAINT rtl_member_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: rtl_price_rule rtl_price_rule_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_price_rule
    ADD CONSTRAINT rtl_price_rule_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: rtl_price_rule rtl_price_rule_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_price_rule
    ADD CONSTRAINT rtl_price_rule_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: rtl_store_sale_invoice rtl_store_sale_invoice_workspace_id_store_sale_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_invoice
    ADD CONSTRAINT rtl_store_sale_invoice_workspace_id_store_sale_id_fkey FOREIGN KEY (workspace_id, store_sale_id) REFERENCES public.rtl_store_sale(workspace_id, id) ON DELETE CASCADE;


--
-- Name: rtl_store_sale_key rtl_store_sale_key_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_key
    ADD CONSTRAINT rtl_store_sale_key_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: rtl_store_sale_key rtl_store_sale_key_company_id_store_sale_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_key
    ADD CONSTRAINT rtl_store_sale_key_company_id_store_sale_id_fkey FOREIGN KEY (company_id, store_sale_id) REFERENCES public.rtl_store_sale(workspace_id, id) ON DELETE CASCADE;


--
-- Name: rtl_store_sale_line rtl_store_sale_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_line
    ADD CONSTRAINT rtl_store_sale_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.rtl_store_sale(workspace_id, id) ON DELETE CASCADE;


--
-- Name: rtl_store_sale_line rtl_store_sale_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_line
    ADD CONSTRAINT rtl_store_sale_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: rtl_store_sale_line rtl_store_sale_line_workspace_id_member_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale_line
    ADD CONSTRAINT rtl_store_sale_line_workspace_id_member_id_fkey FOREIGN KEY (workspace_id, member_id) REFERENCES public.rtl_member(workspace_id, id);


--
-- Name: rtl_store_sale rtl_store_sale_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale
    ADD CONSTRAINT rtl_store_sale_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: rtl_store_sale rtl_store_sale_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rtl_store_sale
    ADD CONSTRAINT rtl_store_sale_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_channel_account sal_channel_account_company_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_channel_account
    ADD CONSTRAINT sal_channel_account_company_id_fkey FOREIGN KEY (company_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_deposit sal_deposit_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_deposit
    ADD CONSTRAINT sal_deposit_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: sal_deposit sal_deposit_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_deposit
    ADD CONSTRAINT sal_deposit_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_deposit sal_deposit_workspace_id_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_deposit
    ADD CONSTRAINT sal_deposit_workspace_id_order_id_fkey FOREIGN KEY (workspace_id, order_id) REFERENCES public.sal_order(workspace_id, id);


--
-- Name: sal_order_line sal_order_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order_line
    ADD CONSTRAINT sal_order_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.sal_order(workspace_id, id) ON DELETE CASCADE;


--
-- Name: sal_order_line sal_order_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order_line
    ADD CONSTRAINT sal_order_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: sal_order_line sal_order_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order_line
    ADD CONSTRAINT sal_order_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_order sal_order_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: sal_order sal_order_workspace_id_customer_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_workspace_id_customer_id_fkey FOREIGN KEY (workspace_id, customer_id) REFERENCES public.crm_record(workspace_id, id);


--
-- Name: sal_order sal_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_order sal_order_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_order
    ADD CONSTRAINT sal_order_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_quote_line sal_quote_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote_line
    ADD CONSTRAINT sal_quote_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.sal_quote(workspace_id, id) ON DELETE CASCADE;


--
-- Name: sal_quote_line sal_quote_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote_line
    ADD CONSTRAINT sal_quote_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: sal_quote_line sal_quote_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote_line
    ADD CONSTRAINT sal_quote_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_quote sal_quote_workspace_id_customer_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_workspace_id_customer_id_fkey FOREIGN KEY (workspace_id, customer_id) REFERENCES public.crm_record(workspace_id, id);


--
-- Name: sal_quote sal_quote_workspace_id_deal_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_workspace_id_deal_id_fkey FOREIGN KEY (workspace_id, deal_id) REFERENCES public.crm_record(workspace_id, id);


--
-- Name: sal_quote sal_quote_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_quote
    ADD CONSTRAINT sal_quote_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_return sal_return_adjustment_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return
    ADD CONSTRAINT sal_return_adjustment_request_id_fkey FOREIGN KEY (adjustment_request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: sal_return_line sal_return_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.sal_return(workspace_id, id) ON DELETE CASCADE;


--
-- Name: sal_return_line sal_return_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: sal_return_line sal_return_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: sal_return_line sal_return_line_workspace_id_shipment_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_workspace_id_shipment_line_id_fkey FOREIGN KEY (workspace_id, shipment_line_id) REFERENCES public.sal_shipment_line(workspace_id, id);


--
-- Name: sal_return_line sal_return_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return_line
    ADD CONSTRAINT sal_return_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_return sal_return_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return
    ADD CONSTRAINT sal_return_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_return sal_return_workspace_id_shipment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_return
    ADD CONSTRAINT sal_return_workspace_id_shipment_id_fkey FOREIGN KEY (workspace_id, shipment_id) REFERENCES public.sal_shipment(workspace_id, id);


--
-- Name: sal_shipment_deposit sal_shipment_deposit_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_deposit
    ADD CONSTRAINT sal_shipment_deposit_request_id_fkey FOREIGN KEY (request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: sal_shipment_deposit sal_shipment_deposit_workspace_id_deposit_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_deposit
    ADD CONSTRAINT sal_shipment_deposit_workspace_id_deposit_id_fkey FOREIGN KEY (workspace_id, deposit_id) REFERENCES public.sal_deposit(workspace_id, id);


--
-- Name: sal_shipment_deposit sal_shipment_deposit_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_deposit
    ADD CONSTRAINT sal_shipment_deposit_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_shipment_deposit sal_shipment_deposit_workspace_id_shipment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_deposit
    ADD CONSTRAINT sal_shipment_deposit_workspace_id_shipment_id_fkey FOREIGN KEY (workspace_id, shipment_id) REFERENCES public.sal_shipment(workspace_id, id);


--
-- Name: sal_shipment_line sal_shipment_line_workspace_id_doc_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_line
    ADD CONSTRAINT sal_shipment_line_workspace_id_doc_id_fkey FOREIGN KEY (workspace_id, doc_id) REFERENCES public.sal_shipment(workspace_id, id) ON DELETE CASCADE;


--
-- Name: sal_shipment_line sal_shipment_line_workspace_id_item_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_line
    ADD CONSTRAINT sal_shipment_line_workspace_id_item_id_fkey FOREIGN KEY (workspace_id, item_id) REFERENCES public.inv_item(workspace_id, id);


--
-- Name: sal_shipment_line sal_shipment_line_workspace_id_lot_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_line
    ADD CONSTRAINT sal_shipment_line_workspace_id_lot_id_fkey FOREIGN KEY (workspace_id, lot_id) REFERENCES public.inv_lot(workspace_id, id);


--
-- Name: sal_shipment_line sal_shipment_line_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment_line
    ADD CONSTRAINT sal_shipment_line_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sal_shipment sal_shipment_sale_request_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_sale_request_id_fkey FOREIGN KEY (sale_request_id) REFERENCES public.evt_invoice_request(id);


--
-- Name: sal_shipment sal_shipment_workspace_id_customer_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_workspace_id_customer_id_fkey FOREIGN KEY (workspace_id, customer_id) REFERENCES public.crm_record(workspace_id, id);


--
-- Name: sal_shipment sal_shipment_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: sal_shipment sal_shipment_workspace_id_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_workspace_id_order_id_fkey FOREIGN KEY (workspace_id, order_id) REFERENCES public.sal_order(workspace_id, id);


--
-- Name: sal_shipment sal_shipment_workspace_id_warehouse_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sal_shipment
    ADD CONSTRAINT sal_shipment_workspace_id_warehouse_id_fkey FOREIGN KEY (workspace_id, warehouse_id) REFERENCES public.inv_warehouse(workspace_id, id);


--
-- Name: sales_order sales_order_workspace_id_buyer_wallet_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sales_order
    ADD CONSTRAINT sales_order_workspace_id_buyer_wallet_id_fkey FOREIGN KEY (workspace_id, buyer_wallet_id) REFERENCES public.wallet(workspace_id, id) ON DELETE CASCADE;


--
-- Name: sales_order sales_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sales_order
    ADD CONSTRAINT sales_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: service_delivery service_delivery_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_delivery
    ADD CONSTRAINT service_delivery_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: service_delivery service_delivery_workspace_id_service_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service_delivery
    ADD CONSTRAINT service_delivery_workspace_id_service_id_fkey FOREIGN KEY (workspace_id, service_id) REFERENCES public.service(workspace_id, id) ON DELETE CASCADE;


--
-- Name: service service_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.service
    ADD CONSTRAINT service_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: settlement_import settlement_import_batch_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.settlement_import
    ADD CONSTRAINT settlement_import_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.imp_batch(id);


--
-- Name: settlement_import settlement_import_workspace_id_channel_account_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.settlement_import
    ADD CONSTRAINT settlement_import_workspace_id_channel_account_id_fkey FOREIGN KEY (workspace_id, channel_account_id) REFERENCES public.sal_channel_account(company_id, id);


--
-- Name: settlement_import settlement_import_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.settlement_import
    ADD CONSTRAINT settlement_import_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id);


--
-- Name: shipped_cost_lot shipped_cost_lot_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shipped_cost_lot
    ADD CONSTRAINT shipped_cost_lot_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: shipped_cost_lot shipped_cost_lot_workspace_id_line_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.shipped_cost_lot
    ADD CONSTRAINT shipped_cost_lot_workspace_id_line_id_fkey FOREIGN KEY (workspace_id, line_id) REFERENCES public.order_line(workspace_id, id) ON DELETE CASCADE;


--
-- Name: wallet wallet_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.wallet
    ADD CONSTRAINT wallet_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: webhook_delivery webhook_delivery_workspace_id_endpoint_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery
    ADD CONSTRAINT webhook_delivery_workspace_id_endpoint_id_fkey FOREIGN KEY (workspace_id, endpoint_id) REFERENCES public.webhook_endpoint(workspace_id, id) ON DELETE CASCADE;


--
-- Name: webhook_delivery webhook_delivery_workspace_id_event_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery
    ADD CONSTRAINT webhook_delivery_workspace_id_event_id_fkey FOREIGN KEY (workspace_id, event_id) REFERENCES public.outbound_event(workspace_id, id) ON DELETE CASCADE;


--
-- Name: webhook_delivery webhook_delivery_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_delivery
    ADD CONSTRAINT webhook_delivery_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: webhook_endpoint webhook_endpoint_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoint
    ADD CONSTRAINT webhook_endpoint_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.account(id) ON DELETE SET NULL;


--
-- Name: webhook_endpoint webhook_endpoint_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoint
    ADD CONSTRAINT webhook_endpoint_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: work_order work_order_workspace_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.work_order
    ADD CONSTRAINT work_order_workspace_id_fkey FOREIGN KEY (workspace_id) REFERENCES public.workspace(id) ON DELETE CASCADE;


--
-- Name: workspace workspace_session_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workspace
    ADD CONSTRAINT workspace_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.workspace_session(id) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--


