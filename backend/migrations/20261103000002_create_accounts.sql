-- +goose Up
-- +goose StatementBegin
-- 正式模式的帳號。email_key 是 email 去除前後空白再 casefold 的結果（在應用程式計算，
-- PostgreSQL 的 lower 與 Python 的 casefold 不完全相同），以唯一索引保證不重複；
-- email 保留使用者輸入的寫法，寄信時使用。
-- 速率計數以帳號為單位（APP__RATE_LIMIT_PER_MINUTE），同一帳號開多個工作階段也不會放寬。
CREATE TABLE account (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email TEXT NOT NULL CHECK (char_length(email) BETWEEN 3 AND 254),
    email_key TEXT NOT NULL,
    display_name VARCHAR(100) NOT NULL,
    password_hash TEXT NOT NULL,
    -- TOTP 金鑰以 APP__SECRET_KEY 衍生的 Fernet 金鑰加密；設定中（尚未啟用）時也存在這裡
    totp_secret_enc TEXT,
    totp_enabled BOOLEAN NOT NULL DEFAULT false,
    -- 最近一次用過的 TOTP 時間步，同一期（含誤差範圍內）的碼不能重複使用
    totp_last_step BIGINT,
    -- 備用碼的 HMAC-SHA256（金鑰由 APP__SECRET_KEY 衍生）；用掉一組就從陣列移除
    backup_code_hashes TEXT[] NOT NULL DEFAULT '{}',
    email_verified_at TIMESTAMPTZ,
    disabled_at TIMESTAMPTZ,
    rate_start TIMESTAMPTZ NOT NULL DEFAULT now(),
    rate_count INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (NOT totp_enabled OR totp_secret_enc IS NOT NULL)
);

CREATE UNIQUE INDEX account_email_key_idx ON account (email_key);

-- 登入後的工作階段：cookie `erpcrm_auth` 的權杖只存 sha256。
-- 閒置 12 小時（last_seen_at）或超過 expires_at（建立後 7 天）即失效。
-- active_company_id 只記住上次停在哪家公司，公司資料表在下一個 migration 加入。
CREATE TABLE auth_session (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    token_hash CHAR(64) NOT NULL UNIQUE,
    account_id UUID NOT NULL REFERENCES account (id) ON DELETE CASCADE,
    csrf CHAR(64) NOT NULL,
    active_company_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    ip TEXT,
    user_agent VARCHAR(300),
    -- 這個工作階段累計的再次驗證（改密碼、兩步驟驗證）失敗次數，不分 IP；
    -- 達到上限即刪除工作階段，偷到 cookie 的人無法換 IP 慢慢猜密碼
    reauth_failures INT NOT NULL DEFAULT 0
);

CREATE INDEX auth_session_account_idx ON auth_session (account_id);
CREATE INDEX auth_session_expires_at_idx ON auth_session (expires_at);
CREATE INDEX auth_session_last_seen_at_idx ON auth_session (last_seen_at);

-- 一次性權杖：驗證信箱、重設密碼、邀請。只存 sha256，用過即記下 used_at。
CREATE TABLE auth_token (
    token_hash CHAR(64) PRIMARY KEY,
    purpose TEXT NOT NULL CHECK (purpose IN ('verify_email', 'reset_password', 'invite')),
    account_id UUID REFERENCES account (id) ON DELETE CASCADE,
    email TEXT,
    -- 驗證信的權杖帶著該次註冊填的密碼雜湊與名稱，驗證時才寫進帳號：
    -- 別人先用你的 email 註冊，也無法讓你點的驗證連結套用他設定的密碼
    password_hash TEXT,
    display_name VARCHAR(100),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (account_id IS NOT NULL OR email IS NOT NULL)
);

CREATE INDEX auth_token_account_idx ON auth_token (account_id, purpose);
CREATE INDEX auth_token_expires_at_idx ON auth_token (expires_at);

-- 驗證路由的節流計數。key_hash 是 sha256("<scope>:<值>")，不存明文的 email 或 IP：
-- - login_pair（email＋IP）、login_ip：登入（與需要再次輸入密碼的操作）連續失敗次數與
--   指數退避的鎖定時間；以 email＋IP 為鍵，別人從其他 IP 猜你的密碼不會把你鎖在外面；
-- - login_email：同一個 email 跨所有 IP 的失敗數（滑動一小時：本窗與前一窗），超過上限時
--   只有曾登入成功的裝置（known_device）能登入；
-- - auth_ip：沒有工作階段的驗證路由每個 IP 每分鐘的請求數；
-- - mail_email：同一個 email 在一段時間內最多寄幾封信。
CREATE TABLE login_attempt (
    key_hash TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (
        scope IN ('login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email')
    ),
    failures INT NOT NULL DEFAULT 0,
    last_failure_at TIMESTAMPTZ,
    locked_until TIMESTAMPTZ,
    window_start TIMESTAMPTZ,
    window_count INT NOT NULL DEFAULT 0,
    -- 前一個窗的計數，用來估算滑動視窗（login_email）
    prev_window_count INT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX login_attempt_updated_at_idx ON login_attempt (updated_at);

-- 曾登入成功的裝置：cookie `erpcrm_device` 的權杖只存 sha256，90 天有效。
-- 只用來在某個 email 的跨 IP 失敗數超過上限時，仍讓本人的裝置登入（仍需要密碼與兩步驟驗證）。
CREATE TABLE known_device (
    token_hash CHAR(64) PRIMARY KEY,
    account_id UUID NOT NULL REFERENCES account (id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX known_device_account_idx ON known_device (account_id);
CREATE INDEX known_device_expires_at_idx ON known_device (expires_at);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS known_device;
DROP TABLE IF EXISTS login_attempt;
DROP TABLE IF EXISTS auth_token;
DROP TABLE IF EXISTS auth_session;
DROP TABLE IF EXISTS account;
-- +goose StatementEnd
