-- +goose Up
-- +goose StatementBegin
-- 記帳事務所（只在雲端正式模式使用；自架版沒有事務所，這些表保持空的）。
-- 統一編號選填，只用於顯示（細部設計 §9 第 6 點），不要求唯一。
CREATE TABLE firm (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
    tax_id TEXT CHECK (tax_id ~ '^[0-9]{8}$'),
    created_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 事務所成員：建立者為 firm_owner，受邀加入的同仁為 firm_staff。
-- 移出事務所時 status 改為 removed，紀錄保留；存取權每次請求重新計算，下一個請求就失效
CREATE TABLE firm_member (
    firm_id UUID NOT NULL REFERENCES firm (id) ON DELETE CASCADE,
    account_id UUID NOT NULL REFERENCES account (id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('firm_owner', 'firm_staff')),
    status TEXT NOT NULL CHECK (status IN ('active', 'removed')),
    joined_at TIMESTAMPTZ NOT NULL,
    removed_at TIMESTAMPTZ,
    PRIMARY KEY (firm_id, account_id)
);

CREATE INDEX firm_member_account_idx ON firm_member (account_id);

-- 加入事務所的邀請：與公司邀請相同的權杖機制（只存 sha256、7 天、只能用一次、
-- 接受時登入帳號的 email 必須相同）。另開一張表，公司邀請的權杖不能拿來加入事務所
CREATE TABLE firm_invitation (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id UUID NOT NULL REFERENCES firm (id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    email_key TEXT NOT NULL,
    token_hash CHAR(64) NOT NULL UNIQUE,
    invited_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ,
    accepted_by UUID REFERENCES account (id) ON DELETE SET NULL,
    revoked_at TIMESTAMPTZ
);

CREATE INDEX firm_invitation_firm_email_idx ON firm_invitation (firm_id, email_key);

-- 委任：pending → active → ended，另有 declined。由一方發起（initiated_by），另一方接受後生效
CREATE TABLE engagement (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    firm_id UUID NOT NULL REFERENCES firm (id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'ended', 'declined')),
    initiated_by TEXT NOT NULL CHECK (initiated_by IN ('company', 'firm')),
    invited_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    CHECK ((status = 'active') <= (activated_at IS NOT NULL)),
    CHECK ((status IN ('ended', 'declined')) = (ended_at IS NOT NULL))
);

-- 同一對公司與事務所，同一時間最多一個 pending 或 active 的委任；
-- 並行送出的邀請以 INSERT … ON CONFLICT DO NOTHING 依這個索引去重
CREATE UNIQUE INDEX engagement_open_idx ON engagement (company_id, firm_id)
    WHERE status IN ('pending', 'active');
CREATE INDEX engagement_firm_idx ON engagement (firm_id, status);

-- 委任的負責同仁（firm_staff 只能存取被指派的公司；firm_owner 不需要指派）
CREATE TABLE engagement_assignment (
    engagement_id UUID NOT NULL REFERENCES engagement (id) ON DELETE CASCADE,
    account_id UUID NOT NULL REFERENCES account (id) ON DELETE CASCADE,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (engagement_id, account_id)
);

CREATE INDEX engagement_assignment_account_idx ON engagement_assignment (account_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS engagement_assignment;
DROP TABLE IF EXISTS engagement;
DROP TABLE IF EXISTS firm_invitation;
DROP TABLE IF EXISTS firm_member;
DROP TABLE IF EXISTS firm;
-- +goose StatementEnd
