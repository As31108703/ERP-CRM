-- +goose Up
-- +goose StatementBegin
-- 會計科目表（子專案 3 Task 2）。啟用 accounting 的公司在建立時由掛鉤 "erp.accounting" 依
-- acc_company_setting.coa_template 在同一個交易建立範本科目與系統角色；之前建立的公司沒有
-- 啟用 accounting，不補資料。
-- 科目的身分是 id（歷史傳票指向 id，不指向代碼）；code 是公司的科目屬性，公司內唯一。
-- category 由官方一級代碼決定，建立後不可改；有子科目的科目 postable = false。
CREATE TABLE acc_account (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    code TEXT NOT NULL CHECK (code <> ''),
    name TEXT NOT NULL CHECK (name <> ''),
    parent_id UUID,
    level SMALLINT NOT NULL CHECK (level BETWEEN 1 AND 9),
    category TEXT NOT NULL CHECK (
        category IN (
            'asset', 'liability', 'equity', 'revenue', 'cost', 'expense', 'non_operating',
            'income_tax'
        )
    ),
    normal_side TEXT NOT NULL CHECK (normal_side IN ('debit', 'credit')),
    postable BOOLEAN NOT NULL DEFAULT true,
    cost_class TEXT CHECK (cost_class IN ('mfg_labor', 'mfg_overhead')),
    requires_party BOOLEAN NOT NULL DEFAULT false,
    template_code TEXT,
    explanation TEXT,
    channel_account_id UUID,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, code),
    FOREIGN KEY (company_id, parent_id) REFERENCES acc_account (company_id, id),
    FOREIGN KEY (company_id, channel_account_id)
        REFERENCES sal_channel_account (company_id, id)
);
CREATE INDEX acc_account_parent_idx ON acc_account (company_id, parent_id);
-- 每個通路帳號最多一個待撥款細項
CREATE UNIQUE INDEX acc_account_channel_key
    ON acc_account (company_id, channel_account_id) WHERE channel_account_id IS NOT NULL;

-- 系統角色所在的科目：一個角色同一時間只在一個科目上，一個科目可以有多個角色。
CREATE TABLE acc_account_role (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    account_id UUID NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, role),
    FOREIGN KEY (company_id, account_id) REFERENCES acc_account (company_id, id)
);
CREATE INDEX acc_account_role_account_idx ON acc_account_role (company_id, account_id);

-- 銀行帳戶：(bank_code, account_no) 是權威鍵（帳號只留數字），公司內唯一；
-- account_id 是新增時自動建立的 bank 角色母科目的子科目（例如 1113-01）。
CREATE TABLE acc_bank_account (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    bank_code CHAR(3) NOT NULL CHECK (bank_code ~ '^[0-9]{3}$'),
    branch_code TEXT CHECK (branch_code ~ '^[0-9]{1,7}$'),
    account_no TEXT NOT NULL CHECK (account_no ~ '^[0-9]{6,16}$'),
    display_name TEXT NOT NULL CHECK (display_name <> ''),
    account_id UUID NOT NULL,
    opening_date DATE,
    archived_at TIMESTAMPTZ,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, bank_code, account_no),
    UNIQUE (company_id, account_id),
    FOREIGN KEY (company_id, account_id) REFERENCES acc_account (company_id, id)
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_bank_account;
DROP TABLE IF EXISTS acc_account_role;
DROP TABLE IF EXISTS acc_account;
-- +goose StatementEnd
