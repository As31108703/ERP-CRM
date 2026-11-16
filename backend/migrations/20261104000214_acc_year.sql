-- +goose Up
-- +goose StatementBegin
-- 年結、年度封存包與定期傳票（子專案 3 Task 21）。

-- 會計年度：fiscal_year 以年度最後一個月所在的西元年表示（與決算調整期 yyyy13 相同）。
-- 沒有資料列的年度視為還沒年結。年結時 status = closed，記下年結的人與時間、封存包 manifest.json
-- 的 SHA-256（同時寫進稽核紀錄）；重新開啟時 status = open、清掉封存包的欄位（封存包檔案留著，
-- 下次年結時取代）。
CREATE TABLE acc_year (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    fiscal_year INT NOT NULL CHECK (fiscal_year BETWEEN 1900 AND 9999),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    closed_at TIMESTAMPTZ,
    closed_by UUID,
    closed_by_label TEXT,
    manifest_sha256 TEXT CHECK (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    archive_size BIGINT CHECK (archive_size >= 0),
    reopen_count INT NOT NULL DEFAULT 0 CHECK (reopen_count >= 0),
    row_version INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, fiscal_year),
    CHECK ((status = 'closed') = (closed_at IS NOT NULL))
);

-- 定期傳票：把一張已過帳的傳票存成範本（lines 是明細的 JSON 陣列：account_id、debit、credit、
-- party_kind、party_id、memo），每月 day_of_month 號由每日工作產生一張草稿。next_run_on 是下一次
-- 要產生的日期；停用（archived_at）後不再產生。
CREATE TABLE acc_recurring (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    name TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
    summary TEXT NOT NULL CHECK (char_length(summary) BETWEEN 1 AND 200),
    lines JSONB NOT NULL CHECK (jsonb_typeof(lines) = 'array'),
    day_of_month SMALLINT NOT NULL CHECK (day_of_month BETWEEN 1 AND 28),
    next_run_on DATE,
    source_voucher_id UUID,
    archived_at TIMESTAMPTZ,
    -- 每日工作上次產生草稿失敗的原因與時間；下次成功時清掉。只存固定的白話說明與錯誤代碼，
    -- 不存命令的錯誤訊息（可能帶金額）
    last_failure TEXT CHECK (char_length(last_failure) <= 300),
    last_failed_at TIMESTAMPTZ,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    row_version INT NOT NULL DEFAULT 1,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, source_voucher_id) REFERENCES acc_voucher (company_id, id)
);
CREATE INDEX acc_recurring_due_idx ON acc_recurring (next_run_on) WHERE archived_at IS NULL;
CREATE INDEX acc_recurring_source_idx ON acc_recurring (company_id, source_voucher_id);

-- 定期傳票每個月份只產生一次：(recurring_id, yyyymm) 唯一。
CREATE TABLE acc_recurring_run (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    recurring_id UUID NOT NULL,
    yyyymm TEXT NOT NULL CHECK (yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'),
    voucher_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, recurring_id, yyyymm),
    FOREIGN KEY (company_id, recurring_id) REFERENCES acc_recurring (company_id, id),
    FOREIGN KEY (company_id, voucher_id) REFERENCES acc_voucher (company_id, id)
);
CREATE INDEX acc_recurring_run_voucher_idx ON acc_recurring_run (company_id, voucher_id);

-- 新的系統角色「折舊」（年結第 2 步提醒有沒有記折舊）：已建立的公司依科目表範本放到 6125
-- （兩個範本都是 6125 折舊，與 `templates.*.ROLE_CODES` 相同；新公司由建立公司時放上）。
-- 只放在仍是營業費用、沒有封存、可以入帳的 6125 上。
INSERT INTO acc_account_role (company_id, role, account_id, updated_at)
SELECT a.company_id, 'depreciation', a.id, now()
FROM acc_account a
WHERE a.code = '6125' AND a.category = 'expense' AND a.archived_at IS NULL AND a.postable
ON CONFLICT (company_id, role) DO NOTHING;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DELETE FROM acc_account_role WHERE role = 'depreciation';
DROP TABLE IF EXISTS acc_recurring_run;
DROP TABLE IF EXISTS acc_recurring;
DROP TABLE IF EXISTS acc_year;
-- +goose StatementEnd
