-- +goose Up
-- +goose StatementBegin
-- 正式模式的稽核紀錄（細部設計 §5.8），只能新增：UPDATE、DELETE 與 TRUNCATE 一律由 trigger 拒絕。
-- 這只擋應用程式與一般操作：superuser 或資料表擁有者仍能以 ALTER TABLE … DISABLE TRIGGER、
-- SET session_replication_role = replica 或 DROP TABLE 繞過；正式環境的應用程式帳號不應該
-- 擁有這些權限（雜湊鏈等更強的防竄改留待子專案 3 依法規決定）。
-- 不設外鍵：稽核紀錄要比它提到的帳號、公司與事務所活得久，外鍵的串聯動作（SET NULL、
-- CASCADE）本身也是 UPDATE 或 DELETE，會被 trigger 擋下。
-- company_id 可以是 null：驗證事件（登入、登入失敗…）屬於帳號，不屬於任何公司；
-- account_id 也可以是 null：以不存在的 email 登入失敗時沒有帳號。
-- firm_id：以記帳事務所身分操作時才有（Task 7 的委任）。
-- changes：有變動的欄位的前後值；個資欄位只記 {"changed": true}。
CREATE TABLE audit_log (
    id BIGSERIAL PRIMARY KEY,
    company_id UUID,
    account_id UUID,
    firm_id UUID,
    event TEXT NOT NULL,
    target_kind TEXT,
    target_id TEXT,
    changes JSONB,
    ip TEXT,
    user_agent TEXT,
    at TIMESTAMPTZ NOT NULL
);

-- 公司的稽核紀錄頁：依公司、時間新到舊分頁
CREATE INDEX audit_log_company_at_idx ON audit_log (company_id, at DESC, id DESC);
-- 公司頁也列出成員的驗證事件（company_id 為 null）
CREATE INDEX audit_log_account_at_idx ON audit_log (account_id, at DESC, id DESC)
    WHERE company_id IS NULL;

CREATE FUNCTION audit_log_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '稽核紀錄只能新增，不能修改或刪除'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER audit_log_immutable
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();

-- TRUNCATE 不觸發逐列的 trigger，另外以語句層級的 trigger 拒絕
CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
DROP TRIGGER IF EXISTS audit_log_immutable ON audit_log;
DROP FUNCTION IF EXISTS audit_log_immutable();
DROP TABLE IF EXISTS audit_log;
-- +goose StatementEnd
