-- +goose Up
-- +goose StatementBegin
-- 正式模式的公司就是升級後的工作區：業務資料仍以 workspace_id 為範圍。
-- 模擬工作區有 session_id、沒有統一編號；正式公司沒有 session_id、一定有統一編號。
-- seq 是正式模式的命令序號（每個命令加 1），history.seq 與收據的版本都取這個值；
-- 同一家公司的寫入以 SELECT … FOR UPDATE 鎖住這一列而依序執行。
ALTER TABLE workspace ALTER COLUMN session_id DROP NOT NULL;
ALTER TABLE workspace
    ADD COLUMN tax_id TEXT CHECK (tax_id ~ '^[0-9]{8}$'),
    ADD COLUMN seq BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN archived_at TIMESTAMPTZ;
ALTER TABLE workspace
    ADD CONSTRAINT workspace_kind_check CHECK ((session_id IS NOT NULL) <> (tax_id IS NOT NULL));
-- 一個統一編號只能是一家公司（全部公司中唯一）
CREATE UNIQUE INDEX workspace_tax_id_idx ON workspace (tax_id) WHERE tax_id IS NOT NULL;

-- 公司成員：移除時 status 改為 removed，紀錄保留
CREATE TABLE membership (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    account_id UUID NOT NULL REFERENCES account (id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('active', 'removed')),
    joined_at TIMESTAMPTZ NOT NULL,
    removed_at TIMESTAMPTZ,
    PRIMARY KEY (company_id, account_id)
);

CREATE INDEX membership_account_idx ON membership (account_id);

-- 成員在公司內的角色，一人可兼任多個。bookkeeper 只有自架版能直接指派
-- （雲端版的記帳士經由事務所委任取得，不寫進這張表）
CREATE TABLE membership_role (
    company_id UUID NOT NULL,
    account_id UUID NOT NULL,
    role TEXT NOT NULL CHECK (
        role IN ('owner', 'accountant', 'sales', 'warehouse', 'bookkeeper')
    ),
    PRIMARY KEY (company_id, account_id, role),
    FOREIGN KEY (company_id, account_id)
        REFERENCES membership (company_id, account_id) ON DELETE CASCADE
);

-- 加入公司的邀請：權杖只存 sha256，7 天內有效，只能使用一次。
-- 接受時登入帳號的 email（email_key 比對）必須與邀請相同
CREATE TABLE invitation (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    email_key TEXT NOT NULL,
    roles TEXT[] NOT NULL CHECK (cardinality(roles) > 0),
    token_hash CHAR(64) NOT NULL UNIQUE,
    invited_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ,
    accepted_by UUID REFERENCES account (id) ON DELETE SET NULL,
    revoked_at TIMESTAMPTZ
);

CREATE INDEX invitation_company_email_idx ON invitation (company_id, email_key);

-- 收據：模擬模式以 (session_id, key) 為範圍；正式模式以 (auth_session_id, company_id, key)
-- 為範圍，保留 24 小時後由保留排程清除，沒有張數上限。主鍵改為 seq
ALTER TABLE receipt DROP CONSTRAINT receipt_pkey;
ALTER TABLE receipt ALTER COLUMN session_id DROP NOT NULL;
ALTER TABLE receipt
    ADD COLUMN auth_session_id UUID REFERENCES auth_session (id) ON DELETE CASCADE,
    ADD COLUMN company_id UUID REFERENCES workspace (id) ON DELETE CASCADE;
ALTER TABLE receipt ADD PRIMARY KEY (seq);
ALTER TABLE receipt
    ADD CONSTRAINT receipt_scope_check CHECK (
        (session_id IS NOT NULL) <> (auth_session_id IS NOT NULL)
        AND (auth_session_id IS NULL) = (company_id IS NULL)
    );
CREATE UNIQUE INDEX receipt_session_key_idx ON receipt (session_id, key)
    WHERE session_id IS NOT NULL;
CREATE UNIQUE INDEX receipt_auth_company_key_idx ON receipt (auth_session_id, company_id, key)
    WHERE auth_session_id IS NOT NULL;
CREATE INDEX receipt_production_created_at_idx ON receipt (created_at)
    WHERE auth_session_id IS NOT NULL;

-- 正式模式的歷史順序：history.seq = workspace.seq（模擬模式為 NULL，仍以 version 排序）
ALTER TABLE history ADD COLUMN seq BIGINT;
CREATE INDEX history_workspace_seq_idx ON history (workspace_id, seq) WHERE seq IS NOT NULL;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS history_workspace_seq_idx;
ALTER TABLE history DROP COLUMN IF EXISTS seq;

DELETE FROM receipt WHERE session_id IS NULL;
DROP INDEX IF EXISTS receipt_production_created_at_idx;
DROP INDEX IF EXISTS receipt_auth_company_key_idx;
DROP INDEX IF EXISTS receipt_session_key_idx;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_scope_check;
ALTER TABLE receipt DROP CONSTRAINT IF EXISTS receipt_pkey;
ALTER TABLE receipt DROP COLUMN IF EXISTS company_id;
ALTER TABLE receipt DROP COLUMN IF EXISTS auth_session_id;
ALTER TABLE receipt ALTER COLUMN session_id SET NOT NULL;
ALTER TABLE receipt ADD PRIMARY KEY (session_id, key);

DROP TABLE IF EXISTS invitation;
DROP TABLE IF EXISTS membership_role;
DROP TABLE IF EXISTS membership;

DELETE FROM workspace WHERE session_id IS NULL;
DROP INDEX IF EXISTS workspace_tax_id_idx;
ALTER TABLE workspace DROP CONSTRAINT IF EXISTS workspace_kind_check;
ALTER TABLE workspace DROP COLUMN IF EXISTS archived_at;
ALTER TABLE workspace DROP COLUMN IF EXISTS seq;
ALTER TABLE workspace DROP COLUMN IF EXISTS tax_id;
ALTER TABLE workspace ALTER COLUMN session_id SET NOT NULL;
-- +goose StatementEnd
