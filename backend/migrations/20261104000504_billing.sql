-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 8：雲端版的方案、訂閱、提醒信紀錄與平台稽核紀錄（細部設計 §5.5）。
--
-- - billing_plan：方案是設定資料（平台管理後台維護）。金額是整數元、未稅；`seats`、`record_limit`、
--   `api_keys` 為 NULL 表示不限。種子方案的價格是 0（計畫裁定 21：價格由使用者在平台後台設定，
--   價格為 0 時不能開帳單）。
-- - billing_subscription：每家公司一列（只有雲端正式模式、設定了營運公司時才在建立公司時寫入，
--   preflight R-6）。`created_by` 是建立公司的帳號（每個帳號同時試用中的公司上限，R-7）。
--   `pending_*` 是下一期生效的方案變更。公司刪除（Task 10）時保留：這是我們自己的帳務紀錄。
-- - billing_reminder_log：提醒信去重，同一家公司、同一種提醒、同一個期間只寄一次。
-- - platform_audit_log：平台層的稽核紀錄（營運人員與系統排程），只能新增。`detail` 只放 id、
--   代碼與計數，不放個資。不設外鍵：要比它提到的公司活得久。
CREATE TABLE billing_plan (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    monthly_price INT NOT NULL DEFAULT 0 CHECK (monthly_price >= 0),
    yearly_price INT NOT NULL DEFAULT 0 CHECK (yearly_price >= 0),
    extra_seat_monthly_price INT NOT NULL DEFAULT 0 CHECK (extra_seat_monthly_price >= 0),
    extra_seat_yearly_price INT NOT NULL DEFAULT 0 CHECK (extra_seat_yearly_price >= 0),
    seats INT CHECK (seats IS NULL OR seats >= 1),
    record_limit INT CHECK (record_limit IS NULL OR record_limit >= 0),
    rate_limit_per_minute INT NOT NULL CHECK (rate_limit_per_minute >= 1),
    modules TEXT[] NOT NULL DEFAULT '{}',
    api_keys INT CHECK (api_keys IS NULL OR api_keys >= 0),
    active BOOLEAN NOT NULL DEFAULT TRUE,
    sort INT NOT NULL DEFAULT 0
);

-- seed:begin
-- 種子方案（計畫裁定 21；細部設計 §5.5.1）：試用與標準不含製造模組，進階含全部模組。
-- 模組清單是 `registry.PRODUCTION_MODULES`（測試檢查兩者一致）
INSERT INTO billing_plan (code, name, seats, record_limit, rate_limit_per_minute, modules,
                          api_keys, active, sort)
VALUES
    ('trial', '試用', 5, NULL, 600,
     ARRAY['inventory', 'purchasing', 'sales', 'retail', 'crm', 'accounting', 'einvoice',
           'channels', 'logistics', 'developer', 'settlement_inbox'], NULL, TRUE, 0),
    ('standard', '標準方案', 5, NULL, 600,
     ARRAY['inventory', 'purchasing', 'sales', 'retail', 'crm', 'accounting', 'einvoice',
           'channels', 'logistics', 'developer', 'settlement_inbox'], NULL, TRUE, 10),
    ('advanced', '進階方案', 10, NULL, 600,
     ARRAY['inventory', 'purchasing', 'sales', 'retail', 'manufacturing', 'crm', 'accounting',
           'einvoice', 'channels', 'logistics', 'developer', 'settlement_inbox'], NULL, TRUE, 20)
ON CONFLICT (code) DO NOTHING;
-- seed:end

CREATE TABLE billing_subscription (
    company_id UUID PRIMARY KEY REFERENCES workspace (id),
    plan_code TEXT NOT NULL REFERENCES billing_plan (code),
    cycle TEXT NOT NULL DEFAULT 'monthly' CHECK (cycle IN ('monthly', 'yearly')),
    extra_seats INT NOT NULL DEFAULT 0 CHECK (extra_seats >= 0),
    status TEXT NOT NULL CHECK (status IN ('trialing', 'active', 'past_due', 'read_only',
                                           'cancelled', 'suspended', 'closed')),
    read_only_reason TEXT,
    created_by UUID,
    trial_ends_at TIMESTAMPTZ,
    current_period_start TIMESTAMPTZ,
    current_period_end TIMESTAMPTZ,
    grace_ends_at TIMESTAMPTZ,
    cancel_requested_at TIMESTAMPTZ,
    read_only_until TIMESTAMPTZ,
    purge_after TIMESTAMPTZ,
    pending_plan_code TEXT REFERENCES billing_plan (code),
    pending_cycle TEXT CHECK (pending_cycle IS NULL OR pending_cycle IN ('monthly', 'yearly')),
    pending_extra_seats INT CHECK (pending_extra_seats IS NULL OR pending_extra_seats >= 0),
    suspended_reason TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 每個帳號同時試用中的公司數（建立公司前檢查）
CREATE INDEX billing_subscription_trial_idx ON billing_subscription (created_by)
    WHERE status = 'trialing';

-- backfill:begin
-- 這個 migration 之前建立的公司（開發與試營運資料）：標準方案、年繳、付費中，本期到 migration
-- 執行日加 1 年（計畫裁定 12），上線瞬間不會轉為試用或唯讀
INSERT INTO billing_subscription (company_id, plan_code, cycle, status, current_period_start,
                                  current_period_end)
SELECT id, 'standard', 'yearly', 'active', now(), now() + interval '1 year'
FROM workspace
WHERE tax_id IS NOT NULL
ON CONFLICT (company_id) DO NOTHING;
-- backfill:end

CREATE TABLE billing_reminder_log (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    period_key TEXT NOT NULL,
    sent_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, kind, period_key)
);

CREATE TABLE platform_audit_log (
    id BIGSERIAL PRIMARY KEY,
    at TIMESTAMPTZ NOT NULL,
    actor_kind TEXT NOT NULL CHECK (actor_kind IN ('platform_operator', 'system')),
    operator_id UUID,
    action TEXT NOT NULL,
    company_id UUID,
    detail JSONB
);

CREATE INDEX platform_audit_log_company_idx ON platform_audit_log (company_id, at DESC, id DESC);

CREATE FUNCTION platform_audit_log_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '平台稽核紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER platform_audit_log_immutable
    BEFORE UPDATE OR DELETE ON platform_audit_log
    FOR EACH ROW EXECUTE FUNCTION platform_audit_log_immutable();

-- TRUNCATE 不觸發逐列的 trigger，另外以語句層級的 trigger 拒絕
CREATE TRIGGER platform_audit_log_no_truncate
    BEFORE TRUNCATE ON platform_audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION platform_audit_log_immutable();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS platform_audit_log_no_truncate ON platform_audit_log;
DROP TRIGGER IF EXISTS platform_audit_log_immutable ON platform_audit_log;
DROP FUNCTION IF EXISTS platform_audit_log_immutable();
DROP TABLE IF EXISTS platform_audit_log;
DROP TABLE IF EXISTS billing_reminder_log;
DROP TABLE IF EXISTS billing_subscription;
DROP TABLE IF EXISTS billing_plan;
-- +goose StatementEnd
