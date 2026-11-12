-- +goose Up
-- +goose StatementBegin
-- 銀行對帳（子專案 3 Task 15）：匯入的對帳單、每一筆銀行明細，以及自動比對的建議。

-- 一次匯入的對帳單。file_sha256 在公司內唯一：同一份檔案只能匯入一次（409 statement_duplicate）。
-- period_from／period_to 是檔案裡最早與最晚的交易日；opening_balance／closing_balance 是檔案
-- 第一筆之前與最後一筆之後的餘額（檔案沒有餘額欄時，接上次匯入的最後餘額推算）。
CREATE TABLE acc_bank_statement (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    seq BIGSERIAL NOT NULL,
    bank_account_id UUID NOT NULL,
    period_from DATE NOT NULL,
    period_to DATE NOT NULL CHECK (period_to >= period_from),
    opening_balance BIGINT NOT NULL,
    closing_balance BIGINT NOT NULL,
    file_sha256 TEXT NOT NULL CHECK (file_sha256 ~ '^[0-9a-f]{64}$'),
    file_name TEXT NOT NULL,
    batch_id UUID,
    line_count INT NOT NULL CHECK (line_count >= 0),
    imported_by UUID,
    imported_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, file_sha256),
    FOREIGN KEY (company_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_bank_statement_account_idx
    ON acc_bank_statement (company_id, bank_account_id, period_to);

-- 銀行明細：amount 帶正負號（存入為正、支出為負），整數元。line_key 是這筆交易在帳戶內的
-- 身分（有銀行交易序號時用它，否則是帳戶、交易日、金額、交易後餘額、摘要與同組重複序號的
-- sha256），帳戶內唯一，重疊的檔案不會重複匯入。
-- status：unmatched（還沒對上）→ matched（對上單據或傳票：matched_kind／matched_id，
-- voucher_id 是記下這筆錢的傳票）或 ignored（忽略，note 是原因）。
-- transfer_to_bank_account_id：轉到自己另一個帳戶、對方帳戶還沒匯入相反明細時記下，
-- 之後匯入的相反明細自動對上同一張傳票。明細不能刪除。
CREATE TABLE acc_bank_line (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    seq BIGSERIAL NOT NULL,
    statement_id UUID NOT NULL,
    bank_account_id UUID NOT NULL,
    line_no INT NOT NULL CHECK (line_no >= 1),
    txn_date DATE NOT NULL,
    amount BIGINT NOT NULL CHECK (amount <> 0),
    balance BIGINT,
    summary TEXT,
    memo TEXT,
    counterparty_account TEXT,
    bank_txn_no TEXT,
    line_key TEXT NOT NULL CHECK (char_length(line_key) BETWEEN 1 AND 200),
    status TEXT NOT NULL DEFAULT 'unmatched'
        CHECK (status IN ('unmatched', 'matched', 'ignored')),
    matched_kind TEXT,
    matched_id UUID,
    matched_doc_no TEXT,
    voucher_id UUID,
    transfer_to_bank_account_id UUID,
    note TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, bank_account_id, line_key),
    CHECK ((status = 'matched') = (matched_kind IS NOT NULL AND matched_id IS NOT NULL)),
    CHECK (status <> 'ignored' OR note IS NOT NULL),
    FOREIGN KEY (company_id, statement_id) REFERENCES acc_bank_statement (company_id, id),
    FOREIGN KEY (company_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_bank_line_statement_idx ON acc_bank_line (company_id, statement_id, line_no);
CREATE INDEX acc_bank_line_account_idx ON acc_bank_line (company_id, bank_account_id, txn_date);
CREATE INDEX acc_bank_line_status_idx ON acc_bank_line (company_id, status);
CREATE INDEX acc_bank_line_matched_idx ON acc_bank_line (company_id, matched_kind, matched_id);
-- 一張單據最多對到一筆還在對上的明細（傳票可以同時對到兩個帳戶的轉帳明細，另以下一個索引
-- 限制同一個帳戶內只對一次）
CREATE UNIQUE INDEX acc_bank_line_matched_doc_key ON acc_bank_line (company_id, matched_kind, matched_id)
    WHERE status = 'matched' AND matched_kind <> 'acc_voucher';
CREATE UNIQUE INDEX acc_bank_line_account_voucher_key
    ON acc_bank_line (company_id, bank_account_id, voucher_id)
    WHERE status = 'matched' AND voucher_id IS NOT NULL;
CREATE INDEX acc_bank_line_voucher_idx ON acc_bank_line (company_id, voucher_id);

-- 銀行明細不能刪除（與傳票相同）
CREATE FUNCTION acc_bank_line_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '銀行明細不能刪除，請以「忽略」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_bank_line_guard
    BEFORE DELETE ON acc_bank_line
    FOR EACH ROW EXECUTE FUNCTION acc_bank_line_guard();

CREATE TRIGGER acc_bank_line_no_truncate
    BEFORE TRUNCATE ON acc_bank_line
    FOR EACH STATEMENT EXECUTE FUNCTION acc_bank_line_guard();

-- 自動比對的建議（只在匯入與重新比對時計算，明細狀態改變只經命令）。open_item_ids 是確認
-- 後要沖的未沖項目；doc_kind／doc_id 是 clear_payment 要對上的已登錄單據；statement_id 給
-- 平台撥款（Task 16）。建議是暫存的計算結果，重新比對時整批取代。
CREATE TABLE acc_bank_suggestion (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    line_id UUID NOT NULL,
    rule_order INT NOT NULL,
    kind TEXT NOT NULL CHECK (char_length(kind) BETWEEN 1 AND 50),
    confidence TEXT NOT NULL CHECK (confidence IN ('exact', 'possible')),
    open_item_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    doc_kind TEXT,
    doc_id UUID,
    statement_id UUID,
    label TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, line_id) REFERENCES acc_bank_line (company_id, id)
);
CREATE INDEX acc_bank_suggestion_line_idx ON acc_bank_suggestion (company_id, line_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_bank_suggestion;
DROP TRIGGER IF EXISTS acc_bank_line_no_truncate ON acc_bank_line;
DROP TRIGGER IF EXISTS acc_bank_line_guard ON acc_bank_line;
DROP TABLE IF EXISTS acc_bank_line;
DROP FUNCTION IF EXISTS acc_bank_line_guard();
DROP TABLE IF EXISTS acc_bank_statement;
-- +goose StatementEnd
