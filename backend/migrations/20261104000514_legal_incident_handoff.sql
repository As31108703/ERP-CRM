-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 21：條款版本與同意紀錄、個資事故紀錄、統一編號申請，以及登入節流的兩個新範圍。
--
-- legal_document：服務條款（terms）、隱私權政策（privacy）、個資委託處理條款（dpa）的版本。
-- 由平台管理後台發布，版本依種類自動加 1；發布後不能修改或刪除（trigger 拒絕），只能發新版。
-- `effective_at` 之後才生效；`material_change` 的版本生效後，已同意舊版的帳號要重新同意，
-- `summary` 是給使用者看的差異摘要（重大變更必填）。
CREATE TABLE legal_document (
    id BIGSERIAL PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('terms', 'privacy', 'dpa')),
    version INT NOT NULL CHECK (version > 0),
    effective_at TIMESTAMPTZ NOT NULL,
    content_md TEXT NOT NULL,
    material_change BOOLEAN NOT NULL DEFAULT FALSE,
    summary TEXT NULL,
    published_by UUID NULL REFERENCES platform_operator (id),
    published_at TIMESTAMPTZ NOT NULL,
    UNIQUE (kind, version),
    CHECK (NOT material_change OR summary IS NOT NULL)
);
CREATE INDEX legal_document_effective_idx ON legal_document (kind, effective_at DESC, version DESC);

CREATE FUNCTION legal_document_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '已發布的條款不能修改或刪除，請發布新版本'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER legal_document_immutable
    BEFORE UPDATE OR DELETE ON legal_document
    FOR EACH ROW EXECUTE FUNCTION legal_document_immutable();
CREATE TRIGGER legal_document_no_truncate
    BEFORE TRUNCATE ON legal_document
    FOR EACH STATEMENT EXECUTE FUNCTION legal_document_immutable();

-- legal_acceptance：同意紀錄。帳號同意服務條款與隱私權政策（account_id），老闆代表公司同意
-- 個資委託處理條款（company_id，同時記下代表同意的帳號）。只記最少的資料：種類、版本、時間與
-- 來源 IP（經信任的代理解析的連線來源）。這是我們的契約紀錄，公司停用期滿刪除時保留。
CREATE TABLE legal_acceptance (
    id BIGSERIAL PRIMARY KEY,
    account_id UUID NULL REFERENCES account (id),
    company_id UUID NULL REFERENCES workspace (id),
    document_kind TEXT NOT NULL CHECK (document_kind IN ('terms', 'privacy', 'dpa')),
    version INT NOT NULL,
    accepted_at TIMESTAMPTZ NOT NULL,
    ip TEXT NULL,
    CHECK (account_id IS NOT NULL OR company_id IS NOT NULL),
    FOREIGN KEY (document_kind, version) REFERENCES legal_document (kind, version)
);
CREATE INDEX legal_acceptance_account_idx
    ON legal_acceptance (account_id, document_kind, version DESC) WHERE company_id IS NULL;
CREATE INDEX legal_acceptance_company_idx
    ON legal_acceptance (company_id, document_kind, version DESC) WHERE company_id IS NOT NULL;

-- 同意紀錄是契約證據，寫入後不能改或刪（與 legal_document 相同的 trigger）。唯一的例外是把來源
-- IP 清成 NULL（個資刪除時匿名化，其他欄位不變）。
CREATE FUNCTION legal_acceptance_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.ip IS NULL
        AND (NEW.id, NEW.account_id, NEW.company_id, NEW.document_kind, NEW.version,
             NEW.accepted_at)
            IS NOT DISTINCT FROM
            (OLD.id, OLD.account_id, OLD.company_id, OLD.document_kind, OLD.version,
             OLD.accepted_at)
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '同意紀錄不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER legal_acceptance_immutable
    BEFORE UPDATE OR DELETE ON legal_acceptance
    FOR EACH ROW EXECUTE FUNCTION legal_acceptance_immutable();
CREATE TRIGGER legal_acceptance_no_truncate
    BEFORE TRUNCATE ON legal_acceptance
    FOR EACH STATEMENT EXECUTE FUNCTION legal_acceptance_immutable();

-- 註冊時同意的條款版本跟著驗證信的連結存（`{"documents": [[種類, 版本], …], "at": 時間,
-- "ip": IP}`），驗證 email 時才寫同意紀錄：證明是信箱的主人，別人對未驗證的帳號重新註冊不會
-- 留下記在那個帳號名下的紀錄。
ALTER TABLE auth_token ADD COLUMN legal_accept JSONB NULL;

-- incident：個資事故紀錄（細部設計 §5.6.6）。72 小時的截止時間由知悉時間算出（不存）。
-- 事故紀錄是我們自己的紀錄，公司停用期滿刪除時保留受影響公司的關聯（incident_company）。
CREATE TABLE incident (
    id BIGSERIAL PRIMARY KEY,
    detected_at TIMESTAMPTZ NOT NULL,
    aware_at TIMESTAMPTZ NOT NULL,
    discovery TEXT NOT NULL,
    data_categories TEXT[] NOT NULL DEFAULT '{}',
    estimated_records INT NULL CHECK (estimated_records IS NULL OR estimated_records >= 0),
    measures TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'notified', 'closed')),
    created_by UUID NOT NULL REFERENCES platform_operator (id),
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX incident_created_idx ON incident (created_at DESC, id DESC);

CREATE TABLE incident_company (
    incident_id BIGINT NOT NULL REFERENCES incident (id),
    company_id UUID NOT NULL REFERENCES workspace (id),
    PRIMARY KEY (incident_id, company_id)
);

-- 事故的時間線：只能新增（處理經過的紀錄）
CREATE TABLE incident_event (
    id BIGSERIAL PRIMARY KEY,
    incident_id BIGINT NOT NULL REFERENCES incident (id),
    at TIMESTAMPTZ NOT NULL,
    note TEXT NOT NULL,
    "by" UUID NULL REFERENCES platform_operator (id)
);
CREATE INDEX incident_event_incident_idx ON incident_event (incident_id, at, id);

CREATE FUNCTION incident_event_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '事故時間線只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER incident_event_immutable
    BEFORE UPDATE OR DELETE ON incident_event
    FOR EACH ROW EXECUTE FUNCTION incident_event_immutable();

-- tax_id_claim：統一編號被別人先建立公司時的申請（計畫裁定 17）。同一個帳號同一個統一編號
-- 只能有一筆 open（部分唯一索引）。`note` 是申請人自己寫的說明。
CREATE TABLE tax_id_claim (
    id BIGSERIAL PRIMARY KEY,
    tax_id TEXT NOT NULL CHECK (tax_id ~ '^[0-9]{8}$'),
    claimant_account_id UUID NOT NULL REFERENCES account (id),
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'released', 'rejected')),
    created_at TIMESTAMPTZ NOT NULL,
    decided_by UUID NULL REFERENCES platform_operator (id),
    decided_at TIMESTAMPTZ NULL,
    CHECK ((status = 'open') = (decided_at IS NULL))
);
CREATE UNIQUE INDEX tax_id_claim_open_idx
    ON tax_id_claim (claimant_account_id, tax_id) WHERE status = 'open';
CREATE INDEX tax_id_claim_created_idx ON tax_id_claim (created_at DESC, id DESC);

-- 節流的新範圍（Task 20 的 513 已加入 privacy_lookup，這裡保留）：
-- - tax_id_claim：每個帳號每天的統一編號申請次數；
-- - api_key_ip：開放 API 每個 IP 驗證失敗（401）的次數（preflight R-48）
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail', 'invite_mail_email', 'privacy_lookup',
        'tax_id_claim', 'api_key_ip'
    )
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DELETE FROM login_attempt WHERE scope IN ('tax_id_claim', 'api_key_ip');
ALTER TABLE login_attempt DROP CONSTRAINT login_attempt_scope_check;
ALTER TABLE login_attempt ADD CONSTRAINT login_attempt_scope_check CHECK (
    scope IN (
        'login_pair', 'login_ip', 'login_email', 'auth_ip', 'mail_email',
        'invite_sender', 'invite_mail', 'invite_mail_email', 'privacy_lookup'
    )
);
ALTER TABLE auth_token DROP COLUMN IF EXISTS legal_accept;
DROP TABLE IF EXISTS tax_id_claim;
DROP TRIGGER IF EXISTS incident_event_immutable ON incident_event;
DROP FUNCTION IF EXISTS incident_event_immutable();
DROP TABLE IF EXISTS incident_event;
DROP TABLE IF EXISTS incident_company;
DROP TABLE IF EXISTS incident;
DROP TABLE IF EXISTS legal_acceptance;
DROP FUNCTION IF EXISTS legal_acceptance_immutable();
DROP TRIGGER IF EXISTS legal_document_no_truncate ON legal_document;
DROP TRIGGER IF EXISTS legal_document_immutable ON legal_document;
DROP FUNCTION IF EXISTS legal_document_immutable();
DROP TABLE IF EXISTS legal_document;
-- +goose StatementEnd
