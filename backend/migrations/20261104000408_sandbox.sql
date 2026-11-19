-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 12：模擬模式的開放 API 沙盒（細部設計 §5.14、計畫裁定 2、12）。兩張表都屬於
-- 模擬工作區，隨工作區清除而串聯刪除；不進模擬工作區的快照、備份、history 與錢包。
--
-- - dev_sandbox_order：官網在沙盒建立的訂單。body 是建立時的請求本文（JSON 物件），
--   body_digest 是它的正規化 sha256；status 是沙盒訂單的狀態，version 是對外版本（建立時 1，
--   每次對外狀態改變加 1）。shortages 是接單時缺貨的商品 [{code, shortfall}]。
--   模擬出貨寫 carrier／tracking_number／shipped_at；模擬開立發票寫 invoice_no（ZZ 加 8 位數，
--   每個工作區從 ZZ00000000 依序）與 invoice_issued_at，只能一次。模擬退回與正式相同：不改
--   status（維持 shipped），只記 returned_at，只能一次。
-- - dev_sandbox_cvs_session：沙盒的模擬選店連結（30 分鐘、一次性）。這張表只存連結權杖的
--   sha256（建立連結的回應含網址，照 Idempotency 回放的需要存在 API 金鑰收據裡，24 小時清除
--   由 Task 17 負責）；以複合外鍵綁定建立它的 API 金鑰（金鑰刪除時一起刪除，撤銷或過期時
--   連結立即失效）。
CREATE TABLE dev_sandbox_order (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    external_order_id TEXT NOT NULL CHECK (char_length(external_order_id) BETWEEN 1 AND 64),
    body JSONB NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    body_digest TEXT NOT NULL CHECK (body_digest ~ '^[0-9a-f]{64}$'),
    status TEXT NOT NULL
        CHECK (status IN ('accepted', 'cancelled', 'shipped', 'delivered')),
    version INT NOT NULL CHECK (version >= 1),
    backorder BOOLEAN NOT NULL,
    shortages JSONB NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(shortages) = 'array'),
    carrier TEXT CHECK (char_length(carrier) BETWEEN 1 AND 50),
    tracking_number TEXT CHECK (char_length(tracking_number) BETWEEN 1 AND 50),
    shipped_at TIMESTAMPTZ,
    invoice_no TEXT CHECK (invoice_no ~ '^ZZ[0-9]{8}$'),
    invoice_issued_at TIMESTAMPTZ,
    returned_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    UNIQUE (workspace_id, external_order_id),
    UNIQUE (workspace_id, invoice_no),
    CHECK (backorder = (jsonb_array_length(shortages) > 0)),
    CHECK ((tracking_number IS NULL) = (shipped_at IS NULL)),
    CHECK ((tracking_number IS NULL) = (carrier IS NULL)),
    CHECK ((invoice_no IS NULL) = (invoice_issued_at IS NULL)),
    -- 退回只發生在已出貨、還沒送達的訂單（狀態維持 shipped）
    CHECK (returned_at IS NULL OR status = 'shipped')
);
-- 訂單清單依 (updated_at, id) 分頁
CREATE INDEX dev_sandbox_order_updated_idx ON dev_sandbox_order (workspace_id, updated_at, id);

CREATE TABLE dev_sandbox_cvs_session (
    workspace_id UUID NOT NULL REFERENCES workspace (id) ON DELETE CASCADE,
    id UUID NOT NULL,
    token_hash BYTEA NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    api_key_id UUID NOT NULL,
    sub_type TEXT NOT NULL CHECK (char_length(sub_type) BETWEEN 1 AND 20),
    return_url TEXT NOT NULL CHECK (char_length(return_url) BETWEEN 1 AND 2000),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    store JSONB CHECK (store IS NULL OR jsonb_typeof(store) = 'object'),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, api_key_id) REFERENCES api_key (workspace_id, id) ON DELETE CASCADE,
    CHECK ((used_at IS NULL) = (store IS NULL))
);
CREATE INDEX dev_sandbox_cvs_session_expires_idx ON dev_sandbox_cvs_session (workspace_id, expires_at);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS dev_sandbox_cvs_session;
DROP TABLE IF EXISTS dev_sandbox_order;
-- +goose StatementEnd
