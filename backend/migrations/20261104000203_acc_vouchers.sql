-- +goose Up
-- +goose StatementBegin
-- 傳票核心（子專案 3 Task 4）：總帳期間、傳票與明細、科目餘額、未沖項目與沖帳配對。
-- 帳不可改、不可刪：已過帳（或作廢）的傳票只能改狀態、確認欄位、沖回連結與提醒；
-- 已過帳傳票的明細只能補上 open_item_id；傳票一律不能刪除，草稿的明細可以整份取代。

-- 總帳期間：period 是 yyyymm，或決算調整期 yyyy13。沒有資料列的期間視為未鎖定。
-- locked_by_label 是鎖定當下的身分白話（例如「記帳士 王小明」）；locked_by_role 是鎖定者
-- 當下的角色（bookkeeper 時訊息請使用者「聯絡記帳士」，其他「聯絡老闆」）。
CREATE TABLE acc_period (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'locked')),
    locked_at TIMESTAMPTZ,
    locked_by UUID,
    locked_by_label TEXT,
    locked_by_role TEXT,
    reopen_count INT NOT NULL DEFAULT 0 CHECK (reopen_count >= 0),
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, period),
    CHECK (status = 'open' OR (locked_at IS NOT NULL AND locked_by_label IS NOT NULL))
);

-- 傳票。草稿沒有單號，過帳時依傳票日期的月份取號（JV-yyyymm-nnnn）。
-- (company_id, source_kind, source_id, source_seq) 唯一：防止同一個來源重複入帳的最後一道防線。
CREATE TABLE acc_voucher (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    seq BIGINT GENERATED ALWAYS AS IDENTITY,
    doc_no TEXT,
    voucher_date DATE NOT NULL,
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'),
    kind TEXT NOT NULL CHECK (
        kind IN (
            'auto', 'manual', 'opening', 'reversal', 'closing', 'vat_settlement', 'recurring'
        )
    ),
    display_type TEXT NOT NULL CHECK (display_type IN ('收入', '支出', '轉帳')),
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted', 'voided')),
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'reviewed', 'question')),
    summary TEXT NOT NULL CHECK (summary <> ''),
    source_kind TEXT NOT NULL CHECK (source_kind <> ''),
    source_id TEXT NOT NULL CHECK (source_id <> ''),
    source_seq INT NOT NULL DEFAULT 1 CHECK (source_seq >= 1),
    source_doc_kind TEXT,
    source_doc_id UUID,
    source_doc_no TEXT,
    source_event_type TEXT,
    reverses_voucher_id UUID,
    reversed_by_voucher_id UUID,
    correction_of_voucher_id UUID,
    -- 沖回傳票：沖回（或調整）的原因；作廢的草稿：作廢原因
    reason TEXT,
    prepared_by_kind TEXT NOT NULL CHECK (prepared_by_kind IN ('account', 'system')),
    prepared_by_account_id UUID,
    on_behalf_of_account_id UUID,
    original_actor_account_id UUID,
    posted_by UUID,
    posted_at TIMESTAMPTZ,
    reviewed_by UUID,
    reviewed_at TIMESTAMPTZ,
    reviewer_firm_id UUID,
    voided_by UUID,
    voided_at TIMESTAMPTZ,
    warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, source_kind, source_id, source_seq),
    CHECK (status <> 'posted' OR (doc_no IS NOT NULL AND posted_at IS NOT NULL)),
    FOREIGN KEY (company_id, reverses_voucher_id) REFERENCES acc_voucher (company_id, id),
    FOREIGN KEY (company_id, reversed_by_voucher_id) REFERENCES acc_voucher (company_id, id),
    FOREIGN KEY (company_id, correction_of_voucher_id) REFERENCES acc_voucher (company_id, id)
);
CREATE UNIQUE INDEX acc_voucher_doc_no_key
    ON acc_voucher (company_id, doc_no) WHERE doc_no IS NOT NULL;
CREATE INDEX acc_voucher_date_idx ON acc_voucher (company_id, voucher_date DESC, seq DESC);
CREATE INDEX acc_voucher_period_idx ON acc_voucher (company_id, period, status);
CREATE INDEX acc_voucher_source_doc_idx
    ON acc_voucher (company_id, source_doc_kind, source_doc_id) WHERE source_doc_id IS NOT NULL;

-- 傳票明細：整數元，一列只能一邊大於 0。
CREATE TABLE acc_voucher_line (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    voucher_id UUID NOT NULL,
    seq INT NOT NULL CHECK (seq >= 1),
    account_id UUID NOT NULL,
    debit BIGINT NOT NULL DEFAULT 0,
    credit BIGINT NOT NULL DEFAULT 0,
    party_kind TEXT CHECK (party_kind IN ('customer', 'supplier', 'channel')),
    party_id UUID,
    memo TEXT,
    invoice_no TEXT,
    due_date DATE,
    channel_order_no TEXT,
    open_item_id UUID,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, voucher_id, seq),
    CHECK (debit >= 0 AND credit >= 0 AND (debit > 0) <> (credit > 0)),
    CHECK ((party_kind IS NULL) = (party_id IS NULL)),
    FOREIGN KEY (company_id, voucher_id) REFERENCES acc_voucher (company_id, id),
    FOREIGN KEY (company_id, account_id) REFERENCES acc_account (company_id, id)
);
CREATE INDEX acc_voucher_line_account_idx ON acc_voucher_line (company_id, account_id);

-- 科目餘額：每個科目、期間、往來對象一列，過帳在同一個交易累加。
-- 往來對象可能是空的，唯一索引以 COALESCE 處理（INSERT … ON CONFLICT 用同樣的運算式）。
CREATE TABLE acc_balance (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    account_id UUID NOT NULL,
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'),
    party_kind TEXT,
    party_id UUID,
    debit_total BIGINT NOT NULL DEFAULT 0 CHECK (debit_total >= 0),
    credit_total BIGINT NOT NULL DEFAULT 0 CHECK (credit_total >= 0),
    FOREIGN KEY (company_id, account_id) REFERENCES acc_account (company_id, id)
);
CREATE UNIQUE INDEX acc_balance_key ON acc_balance (
    company_id,
    account_id,
    period,
    (COALESCE(party_kind, '')),
    (COALESCE(party_id, '00000000-0000-0000-0000-000000000000'::uuid))
);

-- 未沖項目：記到 open_items 角色科目的明細過帳時逐筆建立（期初項目沒有原始明細）。
CREATE TABLE acc_open_item (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    account_id UUID NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('receivable', 'payable')),
    dc TEXT NOT NULL CHECK (dc IN ('debit', 'credit')),
    party_kind TEXT CHECK (party_kind IN ('customer', 'supplier', 'channel')),
    party_id UUID,
    origin_voucher_line_id UUID,
    doc_kind TEXT,
    doc_id UUID,
    doc_no TEXT,
    invoice_no TEXT,
    channel_order_no TEXT,
    doc_date DATE NOT NULL,
    due_date DATE,
    amount BIGINT NOT NULL CHECK (amount > 0),
    settled_amount BIGINT NOT NULL DEFAULT 0,
    original_amount BIGINT NOT NULL CHECK (original_amount > 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'settled')),
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    CHECK (settled_amount >= 0 AND settled_amount <= amount),
    CHECK ((status = 'settled') = (settled_amount = amount)),
    CHECK ((party_kind IS NULL) = (party_id IS NULL)),
    FOREIGN KEY (company_id, account_id) REFERENCES acc_account (company_id, id),
    FOREIGN KEY (company_id, origin_voucher_line_id) REFERENCES acc_voucher_line (company_id, id)
);
CREATE INDEX acc_open_item_party_idx
    ON acc_open_item (company_id, account_id, party_kind, party_id, status);
CREATE UNIQUE INDEX acc_open_item_line_key
    ON acc_open_item (company_id, origin_voucher_line_id) WHERE origin_voucher_line_id IS NOT NULL;

-- 沖帳配對：借方項目 × 貸方項目；取消時填 voided_at（不刪除）。
CREATE TABLE acc_item_match (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    debit_item_id UUID NOT NULL,
    credit_item_id UUID NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    source_kind TEXT NOT NULL CHECK (source_kind <> ''),
    source_id TEXT NOT NULL CHECK (source_id <> ''),
    matched_on DATE NOT NULL,
    -- 沖帳記在哪個總帳期間（通常是沖帳日的月份；沖回決算調整期的傳票時是 yyyy13）
    period TEXT NOT NULL CHECK (period ~ '^[0-9]{4}(0[1-9]|1[0-3])$'),
    voided_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, debit_item_id) REFERENCES acc_open_item (company_id, id),
    FOREIGN KEY (company_id, credit_item_id) REFERENCES acc_open_item (company_id, id)
);
CREATE INDEX acc_item_match_debit_idx ON acc_item_match (company_id, debit_item_id);
CREATE INDEX acc_item_match_credit_idx ON acc_item_match (company_id, credit_item_id);

-- 傳票：拒絕 DELETE 與 TRUNCATE；不是草稿的傳票只能改白名單欄位，狀態不能再變
CREATE FUNCTION acc_voucher_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    allowed TEXT[] := ARRAY[
        'status', 'review_status', 'reviewed_by', 'reviewed_at', 'reviewer_firm_id',
        'reversed_by_voucher_id', 'row_version', 'updated_at', 'warnings'
    ];
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF NEW.status = OLD.status
            AND (to_jsonb(NEW) - allowed) = (to_jsonb(OLD) - allowed) THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION '已過帳的傳票不能修改金額、科目或日期，請以沖回或調整更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RAISE EXCEPTION '傳票不能刪除，請以作廢（草稿）或沖回更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_voucher_guard
    BEFORE UPDATE OR DELETE ON acc_voucher
    FOR EACH ROW EXECUTE FUNCTION acc_voucher_guard();

CREATE TRIGGER acc_voucher_no_truncate
    BEFORE TRUNCATE ON acc_voucher
    FOR EACH STATEMENT EXECUTE FUNCTION acc_voucher_guard();

-- 傳票明細：只有草稿傳票的明細可以新增、修改與刪除（新增與修改看 NEW 所屬的傳票，修改與刪除
-- 也看 OLD 所屬的傳票，草稿明細不能搬到已過帳的傳票上）；其他傳票的明細只能補上 open_item_id
CREATE FUNCTION acc_voucher_line_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    old_status TEXT;
    new_status TEXT;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION '傳票明細不能刪除' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT status INTO old_status FROM acc_voucher
            WHERE company_id = OLD.company_id AND id = OLD.voucher_id;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT status INTO new_status FROM acc_voucher
            WHERE company_id = NEW.company_id AND id = NEW.voucher_id;
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF new_status = 'draft' THEN
            RETURN NEW;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF old_status = 'draft' THEN
            RETURN OLD;
        END IF;
    ELSE
        IF old_status = 'draft' AND new_status = 'draft' THEN
            RETURN NEW;
        END IF;
        IF (to_jsonb(NEW) - 'open_item_id') = (to_jsonb(OLD) - 'open_item_id') THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION '已過帳傳票的明細不能新增、修改或刪除，請以沖回或調整更正'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_voucher_line_guard
    BEFORE INSERT OR UPDATE OR DELETE ON acc_voucher_line
    FOR EACH ROW EXECUTE FUNCTION acc_voucher_line_guard();

CREATE TRIGGER acc_voucher_line_no_truncate
    BEFORE TRUNCATE ON acc_voucher_line
    FOR EACH STATEMENT EXECUTE FUNCTION acc_voucher_line_guard();

-- 沖帳配對：不能刪除；只能填一次 voided_at
CREATE FUNCTION acc_item_match_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.voided_at IS NULL AND NEW.voided_at IS NOT NULL
        AND (to_jsonb(NEW) - 'voided_at') = (to_jsonb(OLD) - 'voided_at') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION '沖帳紀錄不能修改或刪除，請以取消沖帳處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_item_match_guard
    BEFORE UPDATE OR DELETE ON acc_item_match
    FOR EACH ROW EXECUTE FUNCTION acc_item_match_guard();

CREATE TRIGGER acc_item_match_no_truncate
    BEFORE TRUNCATE ON acc_item_match
    FOR EACH STATEMENT EXECUTE FUNCTION acc_item_match_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS acc_item_match_no_truncate ON acc_item_match;
DROP TRIGGER IF EXISTS acc_item_match_guard ON acc_item_match;
DROP TRIGGER IF EXISTS acc_voucher_line_no_truncate ON acc_voucher_line;
DROP TRIGGER IF EXISTS acc_voucher_line_guard ON acc_voucher_line;
DROP TRIGGER IF EXISTS acc_voucher_no_truncate ON acc_voucher;
DROP TRIGGER IF EXISTS acc_voucher_guard ON acc_voucher;
DROP TABLE IF EXISTS acc_item_match;
DROP TABLE IF EXISTS acc_open_item;
DROP TABLE IF EXISTS acc_balance;
DROP TABLE IF EXISTS acc_voucher_line;
DROP TABLE IF EXISTS acc_voucher;
DROP TABLE IF EXISTS acc_period;
DROP FUNCTION IF EXISTS acc_item_match_guard();
DROP FUNCTION IF EXISTS acc_voucher_line_guard();
DROP FUNCTION IF EXISTS acc_voucher_guard();
-- +goose StatementEnd
