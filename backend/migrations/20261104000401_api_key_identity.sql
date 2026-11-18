-- +goose Up
-- +goose StatementBegin
-- 子專案 5：API 金鑰身分（官網等外部系統以 `Authorization: Bearer erp_live_…` 呼叫開放 API）。
-- 正式環境的金鑰屬於公司（workspace_id = 公司 id，environment = 'live'）；模擬模式的沙盒金鑰
-- 屬於模擬工作區（environment = 'test'），隨工作區清除而串聯刪除。
-- 只存 secret 的 sha256（secret_hash）與顯示用的末四碼，原文只在建立當下回給使用者一次。
-- channel_account_id：正式環境必須指向 website 通路帳號（由建立命令檢查），以複合外鍵限定
-- 在同一家公司；沙盒金鑰為 NULL。
-- rate_window_start／rate_count：每把金鑰 60 秒視窗的呼叫次數（在獨立的短交易更新）。
CREATE TABLE api_key (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    public_id CHAR(12) NOT NULL UNIQUE CHECK (public_id ~ '^[0-9A-Za-z]{12}$'),
    environment TEXT NOT NULL CHECK (environment IN ('live', 'test')),
    secret_hash BYTEA NOT NULL CHECK (octet_length(secret_hash) = 32),
    last4 CHAR(4) NOT NULL,
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    scopes TEXT[] NOT NULL DEFAULT '{}',
    ip_allowlist CIDR[] NOT NULL DEFAULT '{}',
    return_url_hosts TEXT[] NOT NULL DEFAULT '{}',
    channel_account_id UUID,
    expires_at TIMESTAMPTZ,
    created_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL,
    last_used_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    revoked_by UUID REFERENCES account (id) ON DELETE SET NULL,
    rate_window_start TIMESTAMPTZ,
    rate_count INT NOT NULL DEFAULT 0 CHECK (rate_count >= 0),
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);
CREATE UNIQUE INDEX api_key_id_key ON api_key (id);
CREATE INDEX api_key_workspace_idx ON api_key (workspace_id, created_at DESC);

-- 金鑰收據：範圍 (api_key, key)，保留 24 小時。回放時回原本的狀態碼與回應本文，
-- 所以另存 status_code 與 response_body（只有金鑰收據有，其他收據一律為 NULL；本文一定是
-- JSON 物件）。既有的收據三欄都是 NULL，新的檢查對既有資料恆成立。
-- 以複合外鍵 (company_id, api_key_id) 綁定金鑰所屬的公司或沙盒工作區。
ALTER TABLE receipt
    ADD COLUMN api_key_id UUID,
    ADD COLUMN status_code INT,
    ADD COLUMN response_body JSONB;
ALTER TABLE receipt
    ADD CONSTRAINT receipt_api_key_fkey FOREIGN KEY (company_id, api_key_id)
        REFERENCES api_key (workspace_id, id) ON DELETE CASCADE;
-- session_id（模擬）、auth_session_id（帳號）、system_scope（系統）、api_key_id（API 金鑰）
-- 恰有一項成立；模擬收據沒有 company_id，其餘都有
ALTER TABLE receipt DROP CONSTRAINT receipt_scope_check;
ALTER TABLE receipt
    ADD CONSTRAINT receipt_scope_check CHECK (
        (session_id IS NOT NULL)::int + (auth_session_id IS NOT NULL)::int + system_scope::int
            + (api_key_id IS NOT NULL)::int = 1
        AND (session_id IS NULL) = (company_id IS NOT NULL)
    );
ALTER TABLE receipt
    ADD CONSTRAINT receipt_api_key_response_check CHECK (
        (api_key_id IS NULL) = (status_code IS NULL)
        AND (status_code IS NULL) = (response_body IS NULL)
        AND (response_body IS NULL OR jsonb_typeof(response_body) = 'object')
    );
CREATE UNIQUE INDEX receipt_api_key_key_idx ON receipt (api_key_id, key)
    WHERE api_key_id IS NOT NULL;
CREATE INDEX receipt_api_key_created_at_idx ON receipt (created_at)
    WHERE api_key_id IS NOT NULL;

-- 稽核紀錄：API 金鑰身分（actor_kind = 'api_key'）記下金鑰 id。
-- 只新增欄位（ADD COLUMN 不觸發逐列 trigger）；不設外鍵（稽核紀錄要比金鑰活得久）
ALTER TABLE audit_log ADD COLUMN api_key_id UUID;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE audit_log DROP COLUMN IF EXISTS api_key_id;

DELETE FROM receipt WHERE api_key_id IS NOT NULL;
DROP INDEX IF EXISTS receipt_api_key_created_at_idx;
DROP INDEX IF EXISTS receipt_api_key_key_idx;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_api_key_response_check;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_scope_check;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_api_key_fkey;
ALTER TABLE receipt
    DROP COLUMN IF EXISTS response_body,
    DROP COLUMN IF EXISTS status_code,
    DROP COLUMN IF EXISTS api_key_id;
ALTER TABLE receipt
    ADD CONSTRAINT receipt_scope_check CHECK (
        (session_id IS NOT NULL)::int + (auth_session_id IS NOT NULL)::int + system_scope::int = 1
        AND (session_id IS NULL) = (company_id IS NOT NULL)
    );

DROP TABLE IF EXISTS api_key;
-- +goose StatementEnd
