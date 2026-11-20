-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 11：平台管理後台（`src/modules/platform_admin`，細部設計 §5.5.7）。
--
-- 營運人員的帳號與一般帳號（`account`）完全分開，兩張表沒有任何關聯：一般帳號不能登入平台後台，
-- 營運人員也不能登入一般畫面。
-- - platform_operator：email 存比對鍵（去除前後空白後 casefold），全部營運人員中唯一；
--   密碼 argon2id；TOTP 必填，金鑰以 `APP__SECRET_KEY` 衍生的金鑰加密（purpose
--   `platform operator totp`）；totp_last_step 是用過的最後一個時間步，同一組碼不能重複使用
--   （preflight R-28）。停用的營運人員保留（平台稽核紀錄以 id 對應）。
-- - platform_session：cookie `erpcrm_platform` 的權杖只存 sha256；閒置 30 分鐘、建立後 8 小時失效；
--   reauth_at 是最近一次輸入 TOTP 的時間（登入或重新驗證），敏感操作要求 5 分鐘內；
--   reauth_failures 累計 5 次重新驗證失敗就作廢這個工作階段。
-- - platform_invite：admin 邀請的新營運人員。權杖只存 sha256；TOTP 金鑰在邀請時產生並加密保存，
--   受邀人開啟連結時取得設定網址（不放進信件）。
-- - billing_subscription.suspended_from_*、suspended_at：平台停權前的狀態、唯讀原因與停權時間；
--   解除停權時還原狀態，寬限、試用、唯讀保留與刪除日期依停權天數順延，停權期間付清的帳單補套用。
-- - platform_invite.totp_secret_enc：接受或作廢後清成空字串（不留營運人員 TOTP 金鑰的副本）。
CREATE TABLE platform_operator (
    id UUID PRIMARY KEY,
    email TEXT NOT NULL UNIQUE CHECK (email = lower(email) AND char_length(email) <= 254),
    display_name TEXT NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 100),
    password_hash TEXT NOT NULL,
    totp_secret_enc TEXT NOT NULL,
    totp_last_step BIGINT,
    role TEXT NOT NULL CHECK (role IN ('operator', 'billing', 'admin')),
    disabled_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE platform_session (
    id UUID PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    operator_id UUID NOT NULL REFERENCES platform_operator (id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    reauth_at TIMESTAMPTZ,
    reauth_failures INT NOT NULL DEFAULT 0
);

CREATE INDEX platform_session_operator_idx ON platform_session (operator_id);

CREATE TABLE platform_invite (
    id UUID PRIMARY KEY,
    email TEXT NOT NULL CHECK (email = lower(email) AND char_length(email) <= 254),
    role TEXT NOT NULL CHECK (role IN ('operator', 'billing', 'admin')),
    token_hash TEXT NOT NULL UNIQUE,
    totp_secret_enc TEXT NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    invited_by UUID NOT NULL REFERENCES platform_operator (id),
    created_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX platform_invite_email_idx ON platform_invite (email);

-- 平台寫入的冪等（Idempotency-Key 存在 platform_audit_log.detail.key，24 小時內比對）
CREATE INDEX platform_audit_log_key_idx
    ON platform_audit_log (operator_id, (detail ->> 'key'), at DESC)
    WHERE detail ? 'key';

ALTER TABLE billing_subscription
    ADD COLUMN suspended_from_status TEXT
        CHECK (suspended_from_status IN ('trialing', 'active', 'past_due', 'read_only', 'cancelled')),
    ADD COLUMN suspended_from_reason TEXT,
    ADD COLUMN suspended_at TIMESTAMPTZ;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE billing_subscription
    DROP COLUMN IF EXISTS suspended_at,
    DROP COLUMN IF EXISTS suspended_from_reason,
    DROP COLUMN IF EXISTS suspended_from_status;
DROP INDEX IF EXISTS platform_audit_log_key_idx;
DROP TABLE IF EXISTS platform_invite;
DROP TABLE IF EXISTS platform_session;
DROP TABLE IF EXISTS platform_operator;
-- +goose StatementEnd
