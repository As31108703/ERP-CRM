-- +goose Up
-- +goose StatementBegin
-- 電子發票模組（子專案 4 Task 2）：設定、字軌快照、發票與明細、折讓與明細、作廢與註銷、
-- 通路發票模式、測試環境試開、平台自行開立的提醒。
-- 發票不能改、不能刪：所有 einvoice* 表拒絕 DELETE 與 TRUNCATE（只有尚未送出的發票明細可以
-- 整份取代）；送出後拒絕改金額、買方、載具與稅別，號碼三欄只能由 NULL 寫入一次；
-- 通路發票模式只能新增。更正只能作廢、註銷重開或折讓。
-- 金額一律整數「元」；明細單價沿用子專案 2 的整數「分」（unit_price_minor）。
-- 期別是民國年加雙數月（例如 11512 是 115 年 11–12 月）。

-- 每家公司一列的設定。啟用 einvoice 的公司在建立時由掛鉤 "einvoice.settings" 寫入；
-- 子專案 4 上線前就存在的正式公司由 000303 補建。credential_*_id 指向憑證保管庫
-- （integration_credential，Task 1），HashKey 與 HashIV 存在那裡，不存在這張表。
-- 設定列不是發票：只會跟著公司一起刪除（與其他模組的設定、主檔相同以外鍵串聯），單獨刪除
-- 一律拒絕。發票、折讓等資料表的外鍵不串聯：已有發票的公司不能被刪除。
CREATE TABLE einvoice_setting (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    provider TEXT NOT NULL DEFAULT 'ecpay' CHECK (provider <> ''),
    status TEXT NOT NULL DEFAULT 'not_configured'
        CHECK (status IN ('not_configured', 'testing', 'live', 'suspended')),
    merchant_id_test TEXT,
    merchant_id_live TEXT,
    credential_test_id UUID,
    credential_live_id UUID,
    seller_name TEXT,
    seller_address TEXT,
    person_in_charge TEXT,
    phone TEXT,
    default_carrier_policy TEXT NOT NULL DEFAULT 'vendor_member_carrier'
        CHECK (default_carrier_policy IN ('vendor_member_carrier', 'print')),
    auto_issue BOOLEAN NOT NULL DEFAULT true,
    default_zero_tax_reason TEXT CHECK (default_zero_tax_reason ~ '^7[1-9]$'),
    default_customs_clearance_mark TEXT CHECK (default_customs_clearance_mark IN ('1', '2')),
    wizard_acks JSONB NOT NULL DEFAULT '{}'::jsonb,
    test_ok_at TIMESTAMPTZ,
    live_ok_at TIMESTAMPTZ,
    activated_at TIMESTAMPTZ,
    activated_by UUID,
    suspended_reason TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 字軌快照（從加值中心同步）。號碼由加值中心配發，我方不自行配號。
CREATE TABLE einvoice_track (
    company_id UUID NOT NULL REFERENCES workspace (id),
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{3}(0[2468]|1[02])$'),
    track TEXT NOT NULL CHECK (track ~ '^[A-Z]{2}$'),
    start_no INT NOT NULL CHECK (start_no BETWEEN 0 AND 99999999),
    end_no INT NOT NULL CHECK (end_no BETWEEN 0 AND 99999999),
    invoice_type TEXT NOT NULL DEFAULT '07',
    provider_status TEXT,
    used_count INT NOT NULL DEFAULT 0 CHECK (used_count >= 0),
    synced_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, period, track, start_no),
    CHECK (end_no >= start_no)
);

-- 發票主檔。送給加值中心的 RelateNumber 由 id 換算（Base32，26 字，見 issuing.relate_number）。
-- origin：system 系統開立、external 外部登錄；purpose：sale 一般、reissue 註銷重開。
-- request_id 是子專案 2 的發票請求（手動開立與外部登錄為空）。
CREATE TABLE einvoice (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    origin TEXT NOT NULL CHECK (origin IN ('system', 'external')),
    provider TEXT NOT NULL CHECK (provider <> ''),
    purpose TEXT NOT NULL DEFAULT 'sale' CHECK (purpose IN ('sale', 'reissue')),
    request_id BIGINT REFERENCES evt_invoice_request (id),
    request_kind TEXT CHECK (request_kind IN ('sale', 'deposit', 'platform_periodic')),
    source_kind TEXT CHECK (source_kind <> ''),
    source_id UUID,
    source_seq INT NOT NULL DEFAULT 0 CHECK (source_seq >= 0),
    source_doc_no TEXT,
    channel_account_id UUID,
    channel_order_no TEXT,
    number TEXT CHECK (number ~ '^[A-Z]{2}[0-9]{8}$'),
    random_number TEXT CHECK (random_number ~ '^[0-9]{4}$'),
    issued_at TIMESTAMPTZ,
    period TEXT CHECK (period ~ '^[0-9]{3}(0[2468]|1[02])$'),
    kind TEXT NOT NULL CHECK (kind IN ('b2c', 'b2b')),
    exchange_mode TEXT NOT NULL DEFAULT 'storage' CHECK (exchange_mode IN ('storage', 'exchange')),
    buyer_tax_id TEXT CHECK (buyer_tax_id ~ '^[0-9]{8}$'),
    buyer_name TEXT,
    buyer_email TEXT,
    buyer_address TEXT,
    carrier_type TEXT,
    -- 載具號碼（個資）以 secretbox 加密保存，畫面只顯示遮罩
    carrier_id_enc TEXT,
    donate_npoban TEXT,
    print_mark BOOLEAN NOT NULL DEFAULT false,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('1', '2', '3', '9')),
    zero_tax_reason TEXT CHECK (zero_tax_reason ~ '^7[1-9]$'),
    customs_clearance_mark TEXT CHECK (customs_clearance_mark IN ('1', '2')),
    sales_amount BIGINT NOT NULL DEFAULT 0 CHECK (sales_amount >= 0),
    zero_tax_sales_amount BIGINT NOT NULL DEFAULT 0 CHECK (zero_tax_sales_amount >= 0),
    free_tax_sales_amount BIGINT NOT NULL DEFAULT 0 CHECK (free_tax_sales_amount >= 0),
    tax_amount BIGINT NOT NULL DEFAULT 0 CHECK (tax_amount >= 0),
    total_amount BIGINT NOT NULL DEFAULT 0 CHECK (total_amount >= 0),
    -- 應稅部分的未稅金額與稅額（401 與入帳用；B2C 含稅價拆出）
    taxable_net BIGINT NOT NULL DEFAULT 0 CHECK (taxable_net >= 0),
    taxable_tax BIGINT NOT NULL DEFAULT 0 CHECK (taxable_tax >= 0),
    remark TEXT,
    external_kind TEXT,
    status TEXT NOT NULL CHECK (
        status IN (
            'draft', 'queued', 'issuing', 'issued', 'stored', 'rejected', 'withdrawn',
            'void_pending', 'voided', 'cancel_pending', 'cancelled', 'registered'
        )
    ),
    held_reason TEXT CHECK (held_reason IN ('not_live', 'paused', 'suspended')),
    store_deadline_at TIMESTAMPTZ,
    void_deadline_at TIMESTAMPTZ,
    stored_at TIMESTAMPTZ,
    needs_query BOOLEAN NOT NULL DEFAULT false,
    send_generation INT NOT NULL DEFAULT 0 CHECK (send_generation >= 0),
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error_code TEXT,
    last_error_message TEXT,
    reissued_from_id UUID REFERENCES einvoice (id),
    reissued_to_id UUID REFERENCES einvoice (id),
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1)
);

-- 同一來源同時只有一張有效的系統發票：防止重複開立的最後一道防線
CREATE UNIQUE INDEX einvoice_source_live_idx
    ON einvoice (company_id, source_kind, source_id, source_seq)
    WHERE origin = 'system' AND source_id IS NOT NULL
        AND status NOT IN ('withdrawn', 'voided', 'cancelled');
-- 發票號碼在公司內唯一（撤回的發票從未開立，不占號碼）
CREATE UNIQUE INDEX einvoice_number_idx
    ON einvoice (company_id, number)
    WHERE number IS NOT NULL AND status <> 'withdrawn';
CREATE INDEX einvoice_status_idx ON einvoice (company_id, status, created_at);
CREATE INDEX einvoice_request_idx ON einvoice (company_id, request_id);
CREATE INDEX einvoice_period_idx ON einvoice (company_id, period);

-- 發票明細。qty 與子專案 2 相同精度；unit_price_minor 是整數「分」；amount 是整數「元」。
CREATE TABLE einvoice_line (
    invoice_id UUID NOT NULL REFERENCES einvoice (id),
    seq INT NOT NULL CHECK (seq >= 1),
    product_id UUID,
    description TEXT NOT NULL CHECK (description <> ''),
    qty NUMERIC(18, 4) NOT NULL,
    unit_price_minor BIGINT NOT NULL,
    amount BIGINT NOT NULL,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('1', '2', '3')),
    remark TEXT,
    PRIMARY KEY (invoice_id, seq)
);

-- 折讓證明單。allowance_number 由我方產生（16 字元以內、公司內不重複）。
CREATE TABLE einvoice_allowance (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    invoice_id UUID NOT NULL REFERENCES einvoice (id),
    allowance_number TEXT NOT NULL CHECK (allowance_number ~ '^[A-Za-z0-9-]{1,16}$'),
    provider_allowance_no TEXT,
    source_kind TEXT NOT NULL CHECK (source_kind IN ('sales_return', 'price_adjustment', 'manual')),
    source_id UUID,
    request_id BIGINT REFERENCES evt_invoice_request (id),
    tax_type TEXT NOT NULL CHECK (tax_type IN ('1', '2', '3', '9')),
    amount BIGINT NOT NULL CHECK (amount >= 0),
    tax_amount BIGINT NOT NULL CHECK (tax_amount >= 0),
    total BIGINT NOT NULL CHECK (total >= 0),
    reason TEXT,
    issued_at TIMESTAMPTZ,
    period TEXT CHECK (period ~ '^[0-9]{3}(0[2468]|1[02])$'),
    status TEXT NOT NULL CHECK (
        status IN ('queued', 'issuing', 'issued', 'stored', 'rejected', 'void_pending', 'voided')
    ),
    store_deadline_at TIMESTAMPTZ,
    needs_query BOOLEAN NOT NULL DEFAULT false,
    send_generation INT NOT NULL DEFAULT 0 CHECK (send_generation >= 0),
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error_code TEXT,
    last_error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    UNIQUE (company_id, allowance_number)
);
CREATE INDEX einvoice_allowance_invoice_idx ON einvoice_allowance (invoice_id);
CREATE INDEX einvoice_allowance_request_idx ON einvoice_allowance (company_id, request_id);

CREATE TABLE einvoice_allowance_line (
    allowance_id UUID NOT NULL REFERENCES einvoice_allowance (id),
    seq INT NOT NULL CHECK (seq >= 1),
    description TEXT NOT NULL CHECK (description <> ''),
    qty NUMERIC(18, 4) NOT NULL,
    unit_price_minor BIGINT NOT NULL,
    amount BIGINT NOT NULL,
    tax BIGINT NOT NULL DEFAULT 0,
    tax_type TEXT NOT NULL CHECK (tax_type IN ('1', '2', '3')),
    PRIMARY KEY (allowance_id, seq)
);

-- 作廢（void）與註銷（cancel，重開前）。原因必填（MIG 要求）。
-- corrections：註銷重開時要更正的欄位（重開的新發票依此建立）。
CREATE TABLE einvoice_void (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    invoice_id UUID NOT NULL REFERENCES einvoice (id),
    kind TEXT NOT NULL CHECK (kind IN ('void', 'cancel')),
    reason TEXT NOT NULL CHECK (btrim(reason) <> ''),
    requested_by UUID,
    request_id BIGINT REFERENCES evt_invoice_request (id),
    corrections JSONB,
    status TEXT NOT NULL CHECK (status IN ('queued', 'issuing', 'done', 'rejected')),
    store_deadline_at TIMESTAMPTZ,
    needs_query BOOLEAN NOT NULL DEFAULT false,
    send_generation INT NOT NULL DEFAULT 0 CHECK (send_generation >= 0),
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error_code TEXT,
    last_error_message TEXT,
    done_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1)
);
CREATE INDEX einvoice_void_invoice_idx ON einvoice_void (invoice_id);
CREATE INDEX einvoice_void_request_idx ON einvoice_void (company_id, request_id);

-- 通路帳號的發票模式：只能新增；同一通路帳號以生效時間最新且不晚於訂單成立時間的一列為準
CREATE TABLE einvoice_channel_mode (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    channel_account_id UUID NOT NULL,
    invoice_mode TEXT NOT NULL CHECK (invoice_mode <> ''),
    effective_from TIMESTAMPTZ NOT NULL,
    set_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX einvoice_channel_mode_idx
    ON einvoice_channel_mode (company_id, channel_account_id, effective_from DESC);

-- 測試環境試開的發票：不進正式清單、事件與 401
CREATE TABLE einvoice_trial (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    kind TEXT NOT NULL CHECK (kind IN ('b2c', 'b2b')),
    number TEXT,
    random_number TEXT,
    issued_at TIMESTAMPTZ,
    status TEXT NOT NULL CHECK (status IN ('issued', 'voided', 'failed')),
    last_error_message TEXT,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX einvoice_trial_company_idx ON einvoice_trial (company_id, created_at);

-- 由平台自行開立的彙總發票項目（使用者到平台開立後回來登錄）
CREATE TABLE einvoice_platform_reminder (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    request_id BIGINT REFERENCES evt_invoice_request (id),
    label TEXT NOT NULL,
    amount BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'registered')),
    invoice_id UUID REFERENCES einvoice (id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX einvoice_platform_reminder_idx
    ON einvoice_platform_reminder (company_id, status, created_at);

-- 共用：拒絕 DELETE 與 TRUNCATE
CREATE FUNCTION einvoice_no_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '電子發票的資料不能刪除，請以作廢、註銷重開或折讓更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

-- 發票主檔：拒絕刪除。「已送出」是已有號碼，或狀態不是 draft、queued、rejected：
-- - 已送出的發票不能退回 draft、queued、rejected（例外：還沒拿到號碼的 issuing 可以退回
--   queued 或 rejected，給送出失敗重排或被退件）；
-- - 已送出的發票不能改金額、買方、載具、稅別，也不能改身分與來源欄位（換掉來源會讓「同一
--   來源只有一張有效發票」的索引失效）；
-- - 號碼、隨機碼、開立時間與期別只能由 NULL 寫入一次（期別在開立時與號碼一起寫入）。
CREATE FUNCTION einvoice_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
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

CREATE TRIGGER einvoice_guard
    BEFORE UPDATE OR DELETE ON einvoice
    FOR EACH ROW EXECUTE FUNCTION einvoice_guard();

-- 發票明細：所屬發票尚未送出（狀態是 draft、queued、rejected 而且沒有號碼）時可以新增、
-- 修改與刪除（修正時整份取代）；其他一律拒絕（新增與修改看 NEW 所屬的發票，修改與刪除也看
-- OLD 所屬的發票）。以 FOR SHARE 鎖住發票列，與同時把發票改成 issuing 的交易互斥，
-- 明細不會在送出工作讀取之後才寫進來。
CREATE FUNCTION einvoice_line_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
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

CREATE TRIGGER einvoice_line_guard
    BEFORE INSERT OR UPDATE OR DELETE ON einvoice_line
    FOR EACH ROW EXECUTE FUNCTION einvoice_line_guard();

-- 通路發票模式：只能新增
CREATE FUNCTION einvoice_channel_mode_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '通路發票模式只能新增，請新增一筆新的生效設定'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER einvoice_channel_mode_guard
    BEFORE UPDATE OR DELETE ON einvoice_channel_mode
    FOR EACH ROW EXECUTE FUNCTION einvoice_channel_mode_guard();

-- 設定列：只有公司本身已經刪除（外鍵串聯）時允許刪除
CREATE FUNCTION einvoice_setting_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM workspace WHERE id = OLD.company_id) THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION '電子發票設定不能刪除；要停用請在設定中暫停'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER einvoice_setting_no_delete
    BEFORE DELETE ON einvoice_setting FOR EACH ROW EXECUTE FUNCTION einvoice_setting_guard();
CREATE TRIGGER einvoice_track_no_delete
    BEFORE DELETE ON einvoice_track FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_allowance_no_delete
    BEFORE DELETE ON einvoice_allowance FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_allowance_line_no_delete
    BEFORE DELETE ON einvoice_allowance_line FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_void_no_delete
    BEFORE DELETE ON einvoice_void FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_trial_no_delete
    BEFORE DELETE ON einvoice_trial FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_platform_reminder_no_delete
    BEFORE DELETE ON einvoice_platform_reminder FOR EACH ROW EXECUTE FUNCTION einvoice_no_delete();

-- TRUNCATE 一律拒絕（測試清空資料時以 session_replication_role = replica 略過 trigger）
CREATE TRIGGER einvoice_setting_no_truncate
    BEFORE TRUNCATE ON einvoice_setting FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_track_no_truncate
    BEFORE TRUNCATE ON einvoice_track FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_no_truncate
    BEFORE TRUNCATE ON einvoice FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_line_no_truncate
    BEFORE TRUNCATE ON einvoice_line FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_allowance_no_truncate
    BEFORE TRUNCATE ON einvoice_allowance FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_allowance_line_no_truncate
    BEFORE TRUNCATE ON einvoice_allowance_line
    FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_void_no_truncate
    BEFORE TRUNCATE ON einvoice_void FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_channel_mode_no_truncate
    BEFORE TRUNCATE ON einvoice_channel_mode
    FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_trial_no_truncate
    BEFORE TRUNCATE ON einvoice_trial FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
CREATE TRIGGER einvoice_platform_reminder_no_truncate
    BEFORE TRUNCATE ON einvoice_platform_reminder
    FOR EACH STATEMENT EXECUTE FUNCTION einvoice_no_delete();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：所有電子發票資料連同表一起 drop，不可在正式環境執行。
DROP TABLE IF EXISTS einvoice_platform_reminder;
DROP TABLE IF EXISTS einvoice_trial;
DROP TABLE IF EXISTS einvoice_channel_mode;
DROP TABLE IF EXISTS einvoice_void;
DROP TABLE IF EXISTS einvoice_allowance_line;
DROP TABLE IF EXISTS einvoice_allowance;
DROP TABLE IF EXISTS einvoice_line;
DROP TABLE IF EXISTS einvoice;
DROP TABLE IF EXISTS einvoice_track;
DROP TABLE IF EXISTS einvoice_setting;
DROP FUNCTION IF EXISTS einvoice_channel_mode_guard();
DROP FUNCTION IF EXISTS einvoice_line_guard();
DROP FUNCTION IF EXISTS einvoice_setting_guard();
DROP FUNCTION IF EXISTS einvoice_guard();
DROP FUNCTION IF EXISTS einvoice_no_delete();
-- +goose StatementEnd
