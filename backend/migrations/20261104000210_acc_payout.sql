-- +goose Up
-- +goose StatementBegin
-- 平台撥款對帳與通路結算單據（子專案 3 Task 16）。

-- 一份撥款資料（平台撥款報表或月結對帳單）的一個版本。(company_id, channel_account_id,
-- statement_key) 的每個版本一列：內容雜湊相同不再寫入，不同時新增 version + 1、supersedes_id
-- 指向前一版（不改舊版）。只能新增（trigger 拒絕 UPDATE、DELETE、TRUNCATE）。
-- mismatched_lines 是寫入時 gross − Σ fees 不等於 net 的列號（只供顯示；各列 net 合計不等於
-- net_amount 時不在這裡，撥款明細另以提醒顯示，並擋下確認入帳）。
CREATE TABLE acc_payout_statement (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    seq BIGSERIAL NOT NULL,
    channel_account_id UUID NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('payout', 'monthly_settlement')),
    statement_key TEXT NOT NULL CHECK (char_length(statement_key) BETWEEN 1 AND 200),
    version INT NOT NULL CHECK (version >= 1),
    supersedes_id UUID,
    period_from DATE NOT NULL,
    period_to DATE NOT NULL CHECK (period_to >= period_from),
    payout_date DATE,
    net_amount BIGINT NOT NULL,
    invoice_split JSONB NOT NULL DEFAULT '[]'::jsonb,
    source TEXT NOT NULL CHECK (source IN ('file', 'api')),
    source_ref TEXT,
    schema INT NOT NULL CHECK (schema = 1),
    content_hash TEXT NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    mismatched_lines JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, channel_account_id, statement_key, version),
    FOREIGN KEY (company_id, channel_account_id) REFERENCES sal_channel_account (company_id, id),
    FOREIGN KEY (company_id, supersedes_id) REFERENCES acc_payout_statement (company_id, id)
);
CREATE INDEX acc_payout_statement_channel_idx
    ON acc_payout_statement (company_id, channel_account_id, period_to);
CREATE UNIQUE INDEX acc_payout_statement_supersedes_key
    ON acc_payout_statement (company_id, supersedes_id) WHERE supersedes_id IS NOT NULL;

-- 撥款資料的一列（訂單、退款或平台調整）。fees 是 [{fee_kind, amount, tax_included}]，
-- 正數是平台扣商家的錢、負數是平台補給商家的錢；detail 是平台原始欄位（只供顯示）。只能新增。
CREATE TABLE acc_payout_line (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    statement_id UUID NOT NULL,
    line_seq INT NOT NULL CHECK (line_seq >= 1),
    line_kind TEXT NOT NULL CHECK (line_kind IN ('order', 'refund', 'adjustment')),
    channel_order_no TEXT,
    gross BIGINT NOT NULL,
    fees JSONB NOT NULL DEFAULT '[]'::jsonb,
    net BIGINT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, statement_id, line_seq),
    FOREIGN KEY (company_id, statement_id) REFERENCES acc_payout_statement (company_id, id)
);

CREATE FUNCTION acc_payout_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '撥款資料只能新增：內容有變動時請寫入新版本'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_payout_statement_append_only
    BEFORE UPDATE OR DELETE ON acc_payout_statement
    FOR EACH ROW EXECUTE FUNCTION acc_payout_append_only();
CREATE TRIGGER acc_payout_statement_no_truncate
    BEFORE TRUNCATE ON acc_payout_statement
    FOR EACH STATEMENT EXECUTE FUNCTION acc_payout_append_only();
CREATE TRIGGER acc_payout_line_append_only
    BEFORE UPDATE OR DELETE ON acc_payout_line
    FOR EACH ROW EXECUTE FUNCTION acc_payout_append_only();
CREATE TRIGGER acc_payout_line_no_truncate
    BEFORE TRUNCATE ON acc_payout_line
    FOR EACH STATEMENT EXECUTE FUNCTION acc_payout_append_only();

-- 撥款入帳（「已對帳」只存在這裡）：一份撥款資料確認一次一列；lines 是確認當時每列的比對
-- 結果 [{line_seq, match, open_item_ids, diff, resolution}]。重做時填 reversed_at 與沖回傳票，
-- 同一份撥款資料同時最多一列還有效。不能刪除。
CREATE TABLE acc_payout_match (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    statement_id UUID NOT NULL,
    voucher_id UUID,
    resolutions JSONB NOT NULL DEFAULT '[]'::jsonb,
    lines JSONB NOT NULL DEFAULT '[]'::jsonb,
    confirmed_by UUID,
    confirmed_at TIMESTAMPTZ NOT NULL,
    reversed_at TIMESTAMPTZ,
    reversal_voucher_id UUID,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, statement_id) REFERENCES acc_payout_statement (company_id, id)
);
CREATE UNIQUE INDEX acc_payout_match_active_key
    ON acc_payout_match (company_id, statement_id) WHERE reversed_at IS NULL;

CREATE FUNCTION acc_payout_match_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '撥款入帳紀錄不能刪除，請以「重做撥款入帳」處理'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_payout_match_guard
    BEFORE DELETE ON acc_payout_match
    FOR EACH ROW EXECUTE FUNCTION acc_payout_match_guard();

-- 銀行明細確認「平台撥款」建議時記下沖的是哪一份撥款資料（比對規則 20 用來看這份撥款資料
-- 是否已經有銀行明細沖過：明細仍對上 voucher_id 這張傳票才算數，取消處理後自然失效）。
CREATE TABLE acc_payout_bank_clear (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    statement_id UUID NOT NULL,
    bank_line_id UUID NOT NULL,
    voucher_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, statement_id) REFERENCES acc_payout_statement (company_id, id),
    FOREIGN KEY (company_id, bank_line_id) REFERENCES acc_bank_line (company_id, id)
);
CREATE INDEX acc_payout_bank_clear_statement_idx
    ON acc_payout_bank_clear (company_id, statement_id);
-- 只能新增（與其他撥款資料表相同）
CREATE TRIGGER acc_payout_bank_clear_append_only
    BEFORE UPDATE OR DELETE ON acc_payout_bank_clear
    FOR EACH ROW EXECUTE FUNCTION acc_payout_append_only();
CREATE TRIGGER acc_payout_bank_clear_no_truncate
    BEFORE TRUNCATE ON acc_payout_bank_clear
    FOR EACH STATEMENT EXECUTE FUNCTION acc_payout_append_only();

-- 通路結算單據（藍圖 #41）：月結對帳單確認後，或「產生上月彙總發票請求」時建立，
-- 寫入 platform_periodic 發票請求（request_id）。statement_key 是撥款資料的對帳號碼
-- （沒有撥款資料時是 monthly:{channel_account_id}:{yyyymm}）。同一個通路帳號每月一份。
CREATE TABLE acc_channel_settlement (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    channel_account_id UUID NOT NULL,
    yyyymm TEXT NOT NULL CHECK (yyyymm ~ '^[0-9]{4}(0[1-9]|1[0-2])$'),
    total BIGINT NOT NULL,
    invoice_split JSONB NOT NULL DEFAULT '[]'::jsonb,
    statement_key TEXT NOT NULL CHECK (char_length(statement_key) BETWEEN 1 AND 200),
    payout_statement_id UUID,
    request_id BIGINT REFERENCES evt_invoice_request (id),
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, channel_account_id, yyyymm),
    FOREIGN KEY (company_id, channel_account_id) REFERENCES sal_channel_account (company_id, id),
    FOREIGN KEY (company_id, payout_statement_id)
        REFERENCES acc_payout_statement (company_id, id)
);

-- 撥款傳票拆出的平台手續費進項稅額，等平台開的發票（進項憑證）連結：input_doc_id 為空的
-- 列是還沒連結的（月結第 5 步提醒）。撥款入帳重做時刪除舊傳票的列。
CREATE TABLE acc_fee_input_pending (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    voucher_id UUID NOT NULL,
    channel_account_id UUID NOT NULL,
    vat_period TEXT NOT NULL CHECK (vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'),
    net BIGINT NOT NULL,
    tax BIGINT NOT NULL,
    input_doc_id UUID,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, voucher_id),
    FOREIGN KEY (company_id, channel_account_id) REFERENCES sal_channel_account (company_id, id)
);
CREATE INDEX acc_fee_input_pending_open_idx
    ON acc_fee_input_pending (company_id, vat_period) WHERE input_doc_id IS NULL;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_fee_input_pending;
DROP TABLE IF EXISTS acc_channel_settlement;
DROP TRIGGER IF EXISTS acc_payout_bank_clear_no_truncate ON acc_payout_bank_clear;
DROP TRIGGER IF EXISTS acc_payout_bank_clear_append_only ON acc_payout_bank_clear;
DROP TABLE IF EXISTS acc_payout_bank_clear;
DROP TRIGGER IF EXISTS acc_payout_match_guard ON acc_payout_match;
DROP TABLE IF EXISTS acc_payout_match;
DROP FUNCTION IF EXISTS acc_payout_match_guard();
DROP TRIGGER IF EXISTS acc_payout_line_no_truncate ON acc_payout_line;
DROP TRIGGER IF EXISTS acc_payout_line_append_only ON acc_payout_line;
DROP TRIGGER IF EXISTS acc_payout_statement_no_truncate ON acc_payout_statement;
DROP TRIGGER IF EXISTS acc_payout_statement_append_only ON acc_payout_statement;
DROP TABLE IF EXISTS acc_payout_line;
DROP TABLE IF EXISTS acc_payout_statement;
DROP FUNCTION IF EXISTS acc_payout_append_only();
-- +goose StatementEnd
