-- +goose Up
-- +goose StatementBegin
-- 子專案 2 §5.18 的共用平台元件：事件紀錄與讀取游標、背景工作、系統身分；§5.12 的發票請求。

-- 事件紀錄（全系統唯一，只能新增）。seq 是公司內的遞增序號：在公司列鎖內由 evt_company_seq
-- 取號，同一家公司沒有空號且依提交順序遞增，讀取方以 (company_id, seq) 為游標。
-- 外鍵不設串聯：正式模式的公司不刪除（只封存），串聯刪除本身也會被 trigger 擋下。
CREATE TABLE evt_company_seq (
    company_id UUID PRIMARY KEY REFERENCES workspace (id),
    last_seq BIGINT NOT NULL CHECK (last_seq >= 1)
);

CREATE TABLE evt_business_event (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    seq BIGINT NOT NULL CHECK (seq >= 1),
    event_type TEXT NOT NULL,
    occurred_on DATE NOT NULL,
    doc_kind TEXT,
    doc_id UUID,
    doc_no TEXT,
    reverses_event_id BIGINT REFERENCES evt_business_event (id),
    -- account：使用者操作；system：背景工作（子專案 5 加 api_key，子專案 6 加 platform_operator）
    actor_kind TEXT NOT NULL,
    -- 帳號身分為操作的帳號；系統身分為代表的帳號（例如上傳檔案的人），排程觸發時為 NULL
    actor_account_id UUID,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (company_id, seq)
);

CREATE INDEX evt_business_event_type_idx ON evt_business_event (company_id, event_type, seq);
CREATE INDEX evt_business_event_doc_idx ON evt_business_event (company_id, doc_kind, doc_id);

CREATE FUNCTION evt_business_event_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '事件紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER evt_business_event_immutable
    BEFORE UPDATE OR DELETE ON evt_business_event
    FOR EACH ROW EXECUTE FUNCTION evt_business_event_immutable();

CREATE TRIGGER evt_business_event_no_truncate
    BEFORE TRUNCATE ON evt_business_event
    FOR EACH STATEMENT EXECUTE FUNCTION evt_business_event_immutable();

-- 讀取方的游標：每個讀取方、每家公司處理到哪個 seq
CREATE TABLE evt_consumer_cursor (
    consumer TEXT NOT NULL,
    company_id UUID NOT NULL REFERENCES workspace (id),
    last_seq BIGINT NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, company_id)
);

-- 讀取方處理失敗的事件（游標照樣往前，不卡住後面的事件）；error 已遮蔽密鑰並截斷到 512 字
CREATE TABLE evt_consumer_failure (
    id BIGSERIAL PRIMARY KEY,
    consumer TEXT NOT NULL,
    company_id UUID NOT NULL REFERENCES workspace (id),
    event_id BIGINT NOT NULL REFERENCES evt_business_event (id),
    error TEXT NOT NULL CHECK (char_length(error) <= 512),
    at TIMESTAMPTZ NOT NULL
);

CREATE INDEX evt_consumer_failure_idx ON evt_consumer_failure (consumer, company_id, at DESC);

-- 發票請求（§5.12）：只能新增，只有 status、invoice_no、invoice_date 可以更新
CREATE TABLE evt_invoice_request (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    kind TEXT NOT NULL
        CHECK (kind IN ('sale', 'deposit', 'adjustment', 'withdraw', 'platform_periodic')),
    source_kind TEXT NOT NULL
        CHECK (source_kind IN ('shipment', 'sales_order', 'sales_return', 'channel_settlement')),
    source_id UUID NOT NULL,
    source_doc_no TEXT NOT NULL,
    seq INT NOT NULL CHECK (seq >= 1),
    original_request_id BIGINT REFERENCES evt_invoice_request (id),
    content JSONB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'accepted', 'done', 'withdrawn')),
    invoice_no TEXT,
    invoice_date DATE,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (company_id, source_kind, source_id, kind, seq)
);

CREATE INDEX evt_invoice_request_status_idx ON evt_invoice_request (company_id, status, id);

CREATE FUNCTION evt_invoice_request_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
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

CREATE TRIGGER evt_invoice_request_guard
    BEFORE UPDATE OR DELETE ON evt_invoice_request
    FOR EACH ROW EXECUTE FUNCTION evt_invoice_request_guard();

CREATE TRIGGER evt_invoice_request_no_truncate
    BEFORE TRUNCATE ON evt_invoice_request
    FOR EACH STATEMENT EXECUTE FUNCTION evt_invoice_request_guard();

-- 背景工作（§5.18 第 2 項）。dedup_key 非空時在同一家公司內唯一（平台層工作的 company_id
-- 為空，彼此之間也唯一：NULLS NOT DISTINCT）；沒有 dedup_key 的工作不受限制
CREATE TABLE bg_job (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL,
    company_id UUID REFERENCES workspace (id) ON DELETE CASCADE,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    dedup_key TEXT,
    run_after TIMESTAMPTZ NOT NULL,
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INT NOT NULL CHECK (max_attempts >= 1),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'done', 'failed', 'dead')),
    locked_by TEXT,
    locked_until TIMESTAMPTZ,
    last_error TEXT CHECK (char_length(last_error) <= 512),
    created_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX bg_job_company_dedup_idx ON bg_job (company_id, dedup_key) NULLS NOT DISTINCT
    WHERE dedup_key IS NOT NULL;
-- 工作程序取工作：可執行的狀態依 run_after 排序
CREATE INDEX bg_job_due_idx ON bg_job (run_after, id) WHERE status IN ('queued', 'failed', 'running');
CREATE INDEX bg_job_company_status_idx ON bg_job (company_id, status);

-- 工作程序心跳（每 30 秒）；/api/health 的 worker_ok 看最新一筆是否在 5 分鐘內
CREATE TABLE bg_worker_heartbeat (
    worker_id TEXT PRIMARY KEY,
    beat_at TIMESTAMPTZ NOT NULL
);

-- 系統身分（§5.18 第 3 項）：稽核紀錄記下身分種類與代表的帳號。
-- 只新增欄位（ADD COLUMN 不觸發逐列 trigger），既有紀錄都是帳號身分
ALTER TABLE audit_log
    ADD COLUMN actor_kind TEXT NOT NULL DEFAULT 'account',
    ADD COLUMN on_behalf_of_account_id UUID;

-- 系統收據：範圍 (system, company, key)，保留 24 小時。
-- session_id（模擬）、auth_session_id（帳號）、system_scope（系統）恰有一項成立；
-- 帳號與系統收據都有 company_id，模擬收據沒有
ALTER TABLE receipt ADD COLUMN system_scope BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE receipt DROP CONSTRAINT receipt_scope_check;
ALTER TABLE receipt
    ADD CONSTRAINT receipt_scope_check CHECK (
        (session_id IS NOT NULL)::int + (auth_session_id IS NOT NULL)::int + system_scope::int = 1
        AND (session_id IS NULL) = (company_id IS NOT NULL)
    );
CREATE UNIQUE INDEX receipt_system_company_key_idx ON receipt (company_id, key)
    WHERE system_scope;
CREATE INDEX receipt_system_created_at_idx ON receipt (created_at) WHERE system_scope;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DELETE FROM receipt WHERE system_scope;
DROP INDEX IF EXISTS receipt_system_created_at_idx;
DROP INDEX IF EXISTS receipt_system_company_key_idx;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_scope_check;
ALTER TABLE receipt DROP COLUMN IF EXISTS system_scope;
ALTER TABLE receipt
    ADD CONSTRAINT receipt_scope_check CHECK (
        (session_id IS NOT NULL) <> (auth_session_id IS NOT NULL)
        AND (auth_session_id IS NULL) = (company_id IS NULL)
    );

ALTER TABLE audit_log DROP COLUMN IF EXISTS on_behalf_of_account_id;
ALTER TABLE audit_log DROP COLUMN IF EXISTS actor_kind;

DROP TABLE IF EXISTS bg_worker_heartbeat;
DROP TABLE IF EXISTS bg_job;
DROP TRIGGER IF EXISTS evt_invoice_request_no_truncate ON evt_invoice_request;
DROP TRIGGER IF EXISTS evt_invoice_request_guard ON evt_invoice_request;
DROP TABLE IF EXISTS evt_invoice_request;
DROP FUNCTION IF EXISTS evt_invoice_request_guard();
DROP TABLE IF EXISTS evt_consumer_failure;
DROP TABLE IF EXISTS evt_consumer_cursor;
DROP TRIGGER IF EXISTS evt_business_event_no_truncate ON evt_business_event;
DROP TRIGGER IF EXISTS evt_business_event_immutable ON evt_business_event;
DROP TABLE IF EXISTS evt_business_event;
DROP FUNCTION IF EXISTS evt_business_event_immutable();
DROP TABLE IF EXISTS evt_company_seq;
-- +goose StatementEnd
