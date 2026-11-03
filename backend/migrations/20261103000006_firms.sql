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

-- 送出的委任邀請（發起方看得到的「寄出紀錄」）：每個發起方對每個 email 一筆，重送時更新
-- sent_at。對方同意之前，發起方只看得到這筆紀錄（email、時間），看不到對方是誰、有沒有帳號、
-- 有幾家公司或事務所；不論 email 屬於誰，紀錄都一樣建立（細部設計 §9 第 6 點）
CREATE TABLE engagement_invite (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    initiated_by TEXT NOT NULL CHECK (initiated_by IN ('company', 'firm')),
    company_id UUID REFERENCES workspace (id) ON DELETE CASCADE,
    firm_id UUID REFERENCES firm (id) ON DELETE CASCADE,
    invitee_email TEXT NOT NULL,
    invitee_key TEXT NOT NULL,
    invited_by UUID REFERENCES account (id) ON DELETE SET NULL,
    sent_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    CHECK (
        (initiated_by = 'company' AND company_id IS NOT NULL AND firm_id IS NULL)
        OR (initiated_by = 'firm' AND firm_id IS NOT NULL AND company_id IS NULL)
    )
);

CREATE UNIQUE INDEX engagement_invite_company_idx ON engagement_invite (company_id, invitee_key)
    WHERE initiated_by = 'company';
CREATE UNIQUE INDEX engagement_invite_firm_idx ON engagement_invite (firm_id, invitee_key)
    WHERE initiated_by = 'firm';

-- 委任：pending → active → ended，另有 declined。由一方發起（initiated_by），另一方接受後生效。
-- invite_id 指向建立它的寄出紀錄；發起方在對方接受（activated_at）之前看不到這一列
CREATE TABLE engagement (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    firm_id UUID NOT NULL REFERENCES firm (id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'active', 'ended', 'declined')),
    initiated_by TEXT NOT NULL CHECK (initiated_by IN ('company', 'firm')),
    invite_id UUID REFERENCES engagement_invite (id) ON DELETE SET NULL,
    invited_by UUID REFERENCES account (id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    activated_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    CHECK ((status = 'active') <= (activated_at IS NOT NULL)),
    CHECK ((status IN ('ended', 'declined')) = (ended_at IS NOT NULL))
);

CREATE INDEX engagement_invite_id_idx ON engagement (invite_id);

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

-- 邀請的節流計數：
-- - invite_sender：每個發起帳號每小時送出的委任邀請與事務所同仁邀請合計；
-- - invite_mail：每個收件 email 每小時收到的邀請信，與驗證信、重設密碼信（mail_email）分開，
--   別人大量邀請你也不會擋掉你自己的驗證或重設密碼信
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail'
    )
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DELETE FROM login_attempt WHERE scope IN ('invite_sender', 'invite_mail');
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN ('login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email')
);
DROP TABLE IF EXISTS engagement_assignment;
DROP TABLE IF EXISTS engagement;
DROP TABLE IF EXISTS engagement_invite;
DROP TABLE IF EXISTS firm_invitation;
DROP TABLE IF EXISTS firm_member;
DROP TABLE IF EXISTS firm;
-- +goose StatementEnd
