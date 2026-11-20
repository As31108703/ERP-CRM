-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 12：支援授權與平台支援人員的唯讀身分（細部設計 §5.5.7，preflight R-27）。
--
-- 1. support_grant：公司 owner 允許平台支援人員查看公司資料（v1 只有唯讀 `read`）。時長 1、24 或
--    72 小時（資料庫另外限制最長 72 小時）；`operator_id` 為空時任何有支援能力的營運人員都能進入，
--    否則只有指定的那一位。撤銷寫 `revoked_at`／`revoked_by`（兩者同時有值）。
-- 2. support_session：營運人員在平台後台按「進入」產生的一次性入口（`entry_hash`，60 秒內在
--    主網站兌換一次），兌換後成為支援工作階段（cookie `erpcrm_support` 的權杖只存 sha256，
--    `session_hash`）。到期時間是授權到期與營運人員工作階段 8 小時上限的較早者；每個讀取請求都
--    重新檢查授權（撤銷立刻生效）。以外鍵掛在 support_grant 下面（停用刪除與匯出包由外鍵推得）。
--    `platform_session_id` 不設外鍵：營運人員登出或被停用時由應用程式一併刪除支援工作階段；
--    授權撤銷或到期（到期工作）時刪除依這個授權的所有列（含沒有兌換的入口）。
-- 3. audit_log：`platform_operator_id`（`actor_kind = 'platform_operator'` 的營運人員）與
--    `support_grant_id`（依哪一個授權）。`actor_kind` 沒有 CHECK（preflight R-27），不必修改。
--    稽核紀錄只能新增，兩個欄位都不設外鍵。
CREATE TABLE support_grant (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    created_by UUID NOT NULL,
    scope TEXT NOT NULL DEFAULT 'read' CHECK (scope = 'read'),
    operator_id UUID REFERENCES platform_operator (id),
    starts_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    revoked_by UUID,
    -- 支援讀取的速率（每個授權每分鐘，不論幾位營運人員、幾個工作階段）
    rate_start TIMESTAMPTZ,
    rate_count INT NOT NULL DEFAULT 0,
    CHECK (expires_at > starts_at AND expires_at - starts_at <= INTERVAL '72 hours'),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
);

CREATE INDEX support_grant_company_idx ON support_grant (company_id, starts_at DESC, id DESC);
CREATE INDEX support_grant_live_idx ON support_grant (expires_at) WHERE revoked_at IS NULL;

CREATE TABLE support_session (
    id UUID PRIMARY KEY,
    grant_id BIGINT NOT NULL REFERENCES support_grant (id),
    operator_id UUID NOT NULL REFERENCES platform_operator (id),
    platform_session_id UUID NOT NULL,
    entry_hash TEXT UNIQUE,
    entry_expires_at TIMESTAMPTZ NOT NULL,
    session_hash TEXT UNIQUE,
    started_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    -- 還沒兌換：只有入口權杖；兌換後：只有工作階段權杖
    CHECK ((started_at IS NULL) = (session_hash IS NULL)),
    CHECK (entry_hash IS NULL OR session_hash IS NULL)
);

CREATE INDEX support_session_grant_idx ON support_session (grant_id);
CREATE INDEX support_session_operator_idx ON support_session (operator_id);
CREATE INDEX support_session_platform_idx ON support_session (platform_session_id);

COMMENT ON COLUMN support_session.entry_hash IS '[secret] 支援入口一次性權杖的雜湊';
COMMENT ON COLUMN support_session.session_hash IS '[secret] 支援工作階段權杖的雜湊';

ALTER TABLE audit_log
    ADD COLUMN platform_operator_id UUID,
    ADD COLUMN support_grant_id BIGINT;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE audit_log
    DROP COLUMN IF EXISTS support_grant_id,
    DROP COLUMN IF EXISTS platform_operator_id;
DROP TABLE IF EXISTS support_session;
DROP TABLE IF EXISTS support_grant;
-- +goose StatementEnd
