-- +goose Up
-- +goose StatementBegin
-- 憑證保管庫（子專案 4 §5.3，子專案 5 沿用）：公司填入的第三方金鑰（例如綠界 HashKey／HashIV），
-- 只存密文與顯示用的末四碼。密文以 `APP__SECRET_KEY` 衍生的專用金鑰加密，並綁定
-- `公司|憑證 id|種類|識別`，把一列的密文搬到另一列就解不開。
-- 同一種類可以有多筆（例如兩個 momo 賣場），以 `ref` 區分；沒有指定時為 'default'。
-- 正式模式的資料不能刪除，要換金鑰就覆寫同一列（id 不變）。
CREATE TABLE integration_credential (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (char_length(kind) BETWEEN 1 AND 64),
    ref TEXT NOT NULL DEFAULT 'default' CHECK (char_length(ref) BETWEEN 1 AND 64),
    ciphertext TEXT NOT NULL,
    last4 TEXT,
    key_version INT NOT NULL DEFAULT 1 CHECK (key_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL,
    updated_by UUID
);
CREATE UNIQUE INDEX integration_credential_key ON integration_credential (company_id, kind, ref);

CREATE FUNCTION integration_credential_no_delete() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '外部服務金鑰不能刪除，請改為重新輸入'
        USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER integration_credential_no_delete
    BEFORE DELETE ON integration_credential
    FOR EACH ROW EXECUTE FUNCTION integration_credential_no_delete();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：整張表連同密文一起 drop，回退後公司要重新輸入金鑰。
DROP TRIGGER IF EXISTS integration_credential_no_delete ON integration_credential;
DROP TABLE IF EXISTS integration_credential;
DROP FUNCTION IF EXISTS integration_credential_no_delete();
-- +goose StatementEnd
