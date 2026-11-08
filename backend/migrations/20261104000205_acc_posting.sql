-- +goose Up
-- +goose StatementBegin
-- 自動入帳（子專案 3 Task 6）：每個業務事件恰好處理一次的紀錄。
-- event_id 唯一：重送、重跑、背景與「重新入帳」同時處理同一個事件時，以這一列的列鎖排隊，
-- 只有第一個真的入帳。status：posted（已產生傳票）、skipped（不需要入帳）、failed（入帳失敗，
-- 列在「入帳待處理」）、handled（沒有傳票，由其他處理完成）。紀錄不能刪除。
CREATE TABLE acc_posting_log (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    event_id BIGINT NOT NULL UNIQUE REFERENCES evt_business_event (id),
    seq BIGINT NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('posted', 'skipped', 'failed', 'handled')),
    voucher_id UUID,
    code TEXT,
    message TEXT,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, event_id),
    CHECK (status <> 'posted' OR voucher_id IS NOT NULL),
    FOREIGN KEY (company_id, voucher_id) REFERENCES acc_voucher (company_id, id)
);
CREATE INDEX acc_posting_log_status_idx ON acc_posting_log (company_id, status, seq);

CREATE FUNCTION acc_posting_log_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '入帳紀錄不能刪除' USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_posting_log_guard
    BEFORE DELETE ON acc_posting_log
    FOR EACH ROW EXECUTE FUNCTION acc_posting_log_guard();

CREATE TRIGGER acc_posting_log_no_truncate
    BEFORE TRUNCATE ON acc_posting_log
    FOR EACH STATEMENT EXECUTE FUNCTION acc_posting_log_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS acc_posting_log_no_truncate ON acc_posting_log;
DROP TRIGGER IF EXISTS acc_posting_log_guard ON acc_posting_log;
DROP TABLE IF EXISTS acc_posting_log;
DROP FUNCTION IF EXISTS acc_posting_log_guard();
-- +goose StatementEnd
