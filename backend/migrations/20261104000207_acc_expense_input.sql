-- +goose Up
-- +goose StatementBegin
-- 費用登錄、進項憑證與原始憑證附件（子專案 3 Task 10）。

-- 費用單：單據共同欄位（workspace_id、doc_no…）；傳票在 acc_voucher（source_doc_kind = 'acc_expense'）。
-- account_id 是費用類別（科目本身）；amount 是含稅元。evidence = 'invoice' 時發票格式、號碼、
-- 賣方統編都要有；paid = 'paid' 時要有 pay_from（bank 另要銀行帳戶）；未付款可填供應商
-- （沒有時是「其他」）。bank_line_id、import_row_id 只在建立時寫入（銀行對帳、進項發票匯入的 Task
-- 驗證），之後不改。
CREATE TABLE acc_expense (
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
    account_id UUID NOT NULL,
    description TEXT NOT NULL CHECK (description <> ''),
    amount BIGINT NOT NULL CHECK (amount > 0),
    evidence TEXT NOT NULL CHECK (evidence IN ('invoice', 'receipt')),
    invoice_format TEXT CHECK (invoice_format IN (
        'e_invoice', 'triplicate', 'computer', 'cash_register_triplicate',
        'cash_register_duplicate', 'other_with_tax'
    )),
    invoice_no TEXT,
    seller_tax_id TEXT,
    paid TEXT NOT NULL CHECK (paid IN ('paid', 'unpaid')),
    pay_from TEXT CHECK (pay_from IN ('bank', 'cash')),
    bank_account_id UUID,
    supplier_id UUID,
    -- 扣抵代號：1 可以扣抵、3 不得扣抵（營業稅法第 19 條，例如交際費；稅額計入費用）
    deduction_code TEXT NOT NULL DEFAULT '1' CHECK (deduction_code IN ('1', '3')),
    -- 發票日期（決定進項憑證的申報期別）；沒有時與費用日期相同
    invoice_date DATE,
    bank_line_id UUID,
    import_row_id UUID,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, doc_no),
    CHECK ((evidence = 'invoice') = (invoice_format IS NOT NULL)),
    CHECK (evidence = 'invoice' OR (deduction_code = '1' AND invoice_date IS NULL)),
    CHECK ((evidence = 'invoice') = (invoice_no IS NOT NULL AND seller_tax_id IS NOT NULL)),
    CHECK ((paid = 'paid') = (pay_from IS NOT NULL)),
    CHECK ((pay_from IS NOT DISTINCT FROM 'bank') = (bank_account_id IS NOT NULL)),
    CHECK (paid = 'unpaid' OR supplier_id IS NULL),
    FOREIGN KEY (workspace_id, account_id) REFERENCES acc_account (company_id, id),
    FOREIGN KEY (workspace_id, bank_account_id) REFERENCES acc_bank_account (company_id, id)
);
CREATE INDEX acc_expense_list_idx ON acc_expense (workspace_id, doc_date DESC, seq DESC);
-- 費用類別「最近用過」的排序
CREATE INDEX acc_expense_account_idx ON acc_expense (workspace_id, account_id, doc_date);

-- 進項憑證（細部設計 §5.8）：doc_no 是發票號碼或其他憑證號碼，與賣方統編組成權威鍵；
-- 同一組（賣方統編、號碼）只能有一張有效（active）的憑證，作廢的不佔號碼。
-- format_code 是 401 的格式代號（21、22、25；退出折讓 23、24，連原憑證 original_doc_id）；
-- deduction_code 是扣抵代號（1 進貨及費用、2 固定資產、3 不得扣抵之進貨及費用、4 不得扣抵之固定資產）；
-- vat_period 是申報所屬期別（民國年＋期末月，例如 11512）。
-- source_kind／source_id／source_doc_no：建立這張憑證的來源單據（進貨單、進貨退出單、委外完工入庫單、
-- 費用單），手動登錄時 source_kind = 'manual'。一張發票可以對到好幾張來源單據（例如月結彙開的發票
-- 對到好幾張進貨單），每張來源記在 acc_input_doc_source。
CREATE TABLE acc_input_doc (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    doc_no TEXT NOT NULL CHECK (doc_no <> ''),
    seller_tax_id TEXT NOT NULL CHECK (seller_tax_id ~ '^[0-9]{8}$'),
    doc_date DATE NOT NULL,
    format_code TEXT NOT NULL CHECK (format_code IN ('21', '22', '23', '24', '25')),
    net BIGINT NOT NULL CHECK (net >= 0),
    tax BIGINT NOT NULL CHECK (tax >= 0),
    deduction_code TEXT NOT NULL DEFAULT '1' CHECK (deduction_code IN ('1', '2', '3', '4')),
    vat_period TEXT NOT NULL CHECK (vat_period ~ '^[0-9]{3}(0[1-9]|1[0-2])$'),
    source_kind TEXT NOT NULL,
    source_id UUID,
    source_doc_no TEXT,
    original_doc_id UUID,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
    void_reason TEXT,
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    CHECK ((format_code IN ('23', '24')) = (original_doc_id IS NOT NULL)),
    CHECK ((source_kind = 'manual') = (source_id IS NULL)),
    FOREIGN KEY (company_id, original_doc_id) REFERENCES acc_input_doc (company_id, id)
);
CREATE UNIQUE INDEX acc_input_doc_key_idx ON acc_input_doc (company_id, seller_tax_id, doc_no)
    WHERE status = 'active';
CREATE INDEX acc_input_doc_period_idx ON acc_input_doc (company_id, vat_period, doc_date);
CREATE INDEX acc_input_doc_source_idx ON acc_input_doc (company_id, source_kind, source_id);

-- 進項憑證的來源單據（多對一）：每張來源單據最多掛在一張有效的憑證上。net／tax 是這張來源貢獻的
-- 金額：自動建立的憑證金額是有效來源的合計；手動登錄或費用單建立的憑證只記連結，金額照原本登錄的。
CREATE TABLE acc_input_doc_source (
    company_id UUID NOT NULL,
    id UUID NOT NULL,
    input_doc_id UUID NOT NULL,
    source_kind TEXT NOT NULL,
    source_id UUID NOT NULL,
    source_doc_no TEXT,
    net BIGINT NOT NULL CHECK (net >= 0),
    tax BIGINT NOT NULL CHECK (tax >= 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    FOREIGN KEY (company_id, input_doc_id) REFERENCES acc_input_doc (company_id, id)
);
CREATE UNIQUE INDEX acc_input_doc_source_key_idx
    ON acc_input_doc_source (company_id, source_kind, source_id) WHERE status = 'active';
CREATE INDEX acc_input_doc_source_doc_idx ON acc_input_doc_source (company_id, input_doc_id);

-- 原始憑證附件：檔案存在 {storage_dir}/{path}（path = attachments/{company_id}/{sha256 前 2 碼}/{sha256}），
-- 不進資料庫；同一家公司同一個內容只存一份（重複上傳回傳既有的 id）。
CREATE TABLE acc_attachment (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    sha256 TEXT NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    file_name TEXT NOT NULL CHECK (file_name <> ''),
    mime TEXT NOT NULL CHECK (mime IN ('application/pdf', 'image/jpeg', 'image/png')),
    size BIGINT NOT NULL CHECK (size > 0),
    path TEXT NOT NULL,
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, id),
    UNIQUE (company_id, sha256)
);

-- 附件掛在哪張單據上（一個附件可以掛在多張單據）
CREATE TABLE acc_attachment_link (
    company_id UUID NOT NULL,
    owner_kind TEXT NOT NULL
        CHECK (owner_kind IN ('voucher', 'expense', 'receipt', 'payment', 'bad_debt')),
    owner_id UUID NOT NULL,
    attachment_id UUID NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (company_id, owner_kind, owner_id, attachment_id),
    FOREIGN KEY (company_id, attachment_id) REFERENCES acc_attachment (company_id, id)
);
CREATE INDEX acc_attachment_link_attachment_idx ON acc_attachment_link (company_id, attachment_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS acc_attachment_link;
DROP TABLE IF EXISTS acc_attachment;
DROP TABLE IF EXISTS acc_input_doc_source;
DROP TABLE IF EXISTS acc_input_doc;
DROP TABLE IF EXISTS acc_expense;
-- +goose StatementEnd
