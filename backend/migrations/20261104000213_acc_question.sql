-- +goose Up
-- +goose StatementBegin
-- 記帳士的詢問與公司的回覆（子專案 3 Task 20）：記帳士對一張傳票（或費用、銀行明細）提問，
-- 公司回覆。詢問是 parent_id 為 NULL 的列，回覆的 parent_id 指向那一則詢問。
-- 紀錄只能新增，不能修改或刪除（拒絕 UPDATE、DELETE 與 TRUNCATE）。
-- by_account_id 是寫下這一列的人；firm_id 是以記帳士身分（事務所委任）寫下時的事務所。
CREATE TABLE acc_question (
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    owner_kind TEXT NOT NULL CHECK (owner_kind IN ('voucher', 'expense', 'bank_line')),
    owner_id UUID NOT NULL,
    parent_id UUID,
    text TEXT NOT NULL CHECK (char_length(text) BETWEEN 1 AND 500),
    by_account_id UUID,
    firm_id UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, id),
    CHECK (parent_id IS NULL OR parent_id <> id),
    FOREIGN KEY (company_id, parent_id) REFERENCES acc_question (company_id, id)
);
CREATE INDEX acc_question_owner_idx ON acc_question (company_id, owner_kind, owner_id);
CREATE INDEX acc_question_parent_idx ON acc_question (company_id, parent_id);

CREATE FUNCTION acc_question_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '記帳士的詢問與回覆不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER acc_question_guard
    BEFORE UPDATE OR DELETE ON acc_question
    FOR EACH ROW EXECUTE FUNCTION acc_question_guard();

CREATE TRIGGER acc_question_no_truncate
    BEFORE TRUNCATE ON acc_question
    FOR EACH STATEMENT EXECUTE FUNCTION acc_question_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS acc_question_no_truncate ON acc_question;
DROP TRIGGER IF EXISTS acc_question_guard ON acc_question;
DROP TABLE IF EXISTS acc_question;
DROP FUNCTION IF EXISTS acc_question_guard();
-- +goose StatementEnd
