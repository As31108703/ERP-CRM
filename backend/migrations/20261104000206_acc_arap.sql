-- +goose Up
-- +goose StatementBegin
-- 應收應付（子專案 3 Task 9）：收款單、付款單、沖帳單（含呆帳沖銷）與支票。
-- 單據表頭用子專案 2 的共同欄位（workspace_id、doc_no、doc_date、status…）；傳票在 acc_voucher
-- （source_doc_kind = 單據表名稱、source_doc_id = 單據 id），這裡不另存傳票 id。

-- 收款單：party_kind 是 customer 或 channel。amount 是實收（> 0），fee 是對方少匯的匯費（≥ 0）。
-- 匯款要有 bank_account_id；支票要有 check_no 與 check_due_date。
-- bank_line_id 只在建立時寫入（銀行對帳的 Task 驗證），之後不改。
CREATE TABLE acc_receipt (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT,
    source_id UUID,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    posted_by UUID,
    posted_at TIMESTAMPTZ,
    voided_by UUID,
    voided_at TIMESTAMPTZ,
    void_reason TEXT,
    seq BIGSERIAL NOT NULL,
    party_kind TEXT NOT NULL CHECK (party_kind IN ('customer', 'channel')),
    party_id UUID NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('bank', 'cash', 'check')),
    bank_account_id UUID,
    check_no TEXT,
    check_due_date DATE,
    amount BIGINT NOT NULL CHECK (amount > 0),
    fee BIGINT NOT NULL DEFAULT 0 CHECK (fee >= 0),
    excess_as TEXT NOT NULL DEFAULT 'advance'
        CHECK (excess_as IN ('advance', 'bad_debt_recovery')),
    bank_line_id UUID,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK ((method = 'bank') = (bank_account_id IS NOT NULL)),
    CHECK ((method = 'check') = (check_no IS NOT NULL AND check_due_date IS NOT NULL)),
    FOREIGN KEY (workspace_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_receipt_list_idx ON acc_receipt (workspace_id, doc_date DESC, seq DESC);

-- 收款要沖的未沖項目。沖帳配對記在 acc_item_match（source_kind = 'acc_receipt'、source_id = 收款單 id），
-- 作廢時取消。
CREATE TABLE acc_receipt_alloc (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    open_item_id UUID NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_id, line_no),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES acc_receipt (workspace_id, id),
    FOREIGN KEY (workspace_id, open_item_id) REFERENCES acc_open_item (company_id, id)
);
CREATE INDEX acc_receipt_alloc_item_idx ON acc_receipt_alloc (workspace_id, open_item_id);

-- 付款單：party_kind 是 supplier，或兩者都空（「其他」：只能沖沒有往來對象的其他應付款）。
-- fee 是我方負擔的匯費。
CREATE TABLE acc_payment (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT,
    source_id UUID,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    posted_by UUID,
    posted_at TIMESTAMPTZ,
    voided_by UUID,
    voided_at TIMESTAMPTZ,
    void_reason TEXT,
    seq BIGSERIAL NOT NULL,
    party_kind TEXT CHECK (party_kind IN ('supplier')),
    party_id UUID,
    method TEXT NOT NULL CHECK (method IN ('bank', 'cash', 'check')),
    bank_account_id UUID,
    check_no TEXT,
    check_due_date DATE,
    amount BIGINT NOT NULL CHECK (amount > 0),
    fee BIGINT NOT NULL DEFAULT 0 CHECK (fee >= 0),
    bank_line_id UUID,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK ((party_kind IS NULL) = (party_id IS NULL)),
    CHECK ((method = 'bank') = (bank_account_id IS NOT NULL)),
    CHECK ((method = 'check') = (check_no IS NOT NULL AND check_due_date IS NOT NULL)),
    FOREIGN KEY (workspace_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_payment_list_idx ON acc_payment (workspace_id, doc_date DESC, seq DESC);

CREATE TABLE acc_payment_alloc (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    open_item_id UUID NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_id, line_no),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES acc_payment (workspace_id, id),
    FOREIGN KEY (workspace_id, open_item_id) REFERENCES acc_open_item (company_id, id)
);
CREATE INDEX acc_payment_alloc_item_idx ON acc_payment_alloc (workspace_id, open_item_id);

-- 沖帳單：建立即生效（status = posted），取消沖帳時 voided。kind = 'offset' 是互抵，
-- 'bad_debt' 是沖銷呆帳（reason 必填，attachment_ids 給附件的 Task 連結）。
-- difference_reason：借貸兩邊合計不同時，差額記到哪個角色。
CREATE TABLE acc_settlement (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL,
    doc_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'posted', 'voided')),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    notes TEXT,
    source_kind TEXT,
    source_id UUID,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    posted_by UUID,
    posted_at TIMESTAMPTZ,
    voided_by UUID,
    voided_at TIMESTAMPTZ,
    void_reason TEXT,
    seq BIGSERIAL NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('offset', 'bad_debt')),
    party_kind TEXT NOT NULL CHECK (party_kind IN ('customer', 'supplier', 'channel')),
    party_id UUID NOT NULL,
    difference_reason TEXT
        CHECK (difference_reason IN ('bank_fee', 'sales_discount', 'rounding', 'bad_debt')),
    reason TEXT,
    attachment_ids JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(attachment_ids) = 'array'),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK (kind <> 'bad_debt' OR reason IS NOT NULL)
);
CREATE INDEX acc_settlement_list_idx ON acc_settlement (workspace_id, doc_date DESC, seq DESC);

-- 沖帳單的項目：dc 是原項目的方向。沖帳配對記在 acc_item_match（source_kind = 'acc_settlement'）：
-- 同科目直接配對，或與沖帳傳票產生的項目配對。
CREATE TABLE acc_settlement_item (
    workspace_id UUID NOT NULL,
    id UUID NOT NULL,
    doc_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    source_line_id UUID,
    open_item_id UUID NOT NULL,
    dc TEXT NOT NULL CHECK (dc IN ('debit', 'credit')),
    amount BIGINT NOT NULL CHECK (amount > 0),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_id, line_no),
    FOREIGN KEY (workspace_id, doc_id) REFERENCES acc_settlement (workspace_id, id),
    FOREIGN KEY (workspace_id, open_item_id) REFERENCES acc_open_item (company_id, id)
);
CREATE INDEX acc_settlement_item_item_idx ON acc_settlement_item (workspace_id, open_item_id);

-- 支票：收款單（direction = 'in'）或付款單（'out'）過帳時建立，狀態 holding；兌現或退票各產生
-- 一張傳票。收付款單作廢時，還沒兌現的支票改為 voided。
CREATE TABLE acc_check (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    check_no TEXT NOT NULL CHECK (check_no <> ''),
    due_date DATE NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    party_kind TEXT NOT NULL CHECK (party_kind IN ('customer', 'supplier', 'channel')),
    party_id UUID NOT NULL,
    status TEXT NOT NULL DEFAULT 'holding'
        CHECK (status IN ('holding', 'cleared', 'bounced', 'voided')),
    receipt_id UUID,
    payment_id UUID,
    cleared_voucher_id UUID,
    bounced_voucher_id UUID,
    bank_account_id UUID,
    settled_on DATE,
    bounce_reason TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    CHECK ((direction = 'in') = (receipt_id IS NOT NULL)),
    CHECK ((direction = 'out') = (payment_id IS NOT NULL)),
    FOREIGN KEY (company_id, receipt_id) REFERENCES acc_receipt (workspace_id, id),
    FOREIGN KEY (company_id, payment_id) REFERENCES acc_payment (workspace_id, id),
    FOREIGN KEY (company_id, cleared_voucher_id) REFERENCES acc_voucher (company_id, id),
    FOREIGN KEY (company_id, bounced_voucher_id) REFERENCES acc_voucher (company_id, id),
    FOREIGN KEY (company_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_check_status_idx ON acc_check (company_id, status, due_date);

-- 單據自己的沖帳配對（明細的作廢阻擋、作廢時取消配對）以來源查詢
CREATE INDEX acc_item_match_source_idx ON acc_item_match (company_id, source_kind, source_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS acc_item_match_source_idx;
DROP TABLE IF EXISTS acc_check;
DROP TABLE IF EXISTS acc_settlement_item;
DROP TABLE IF EXISTS acc_settlement;
DROP TABLE IF EXISTS acc_payment_alloc;
DROP TABLE IF EXISTS acc_payment;
DROP TABLE IF EXISTS acc_receipt_alloc;
DROP TABLE IF EXISTS acc_receipt;
-- +goose StatementEnd
