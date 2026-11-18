-- +goose Up
-- +goose StatementBegin
-- 子專案 5 Task 15：正式模式的超商選店工作階段（綠界電子地圖，細部設計 §5.10、§5.14）。
--
-- 綠界電子地圖的回傳沒有檢查碼，所以只信任經過這個一次性網址回來的結果：
-- - 只存權杖的 sha256（token_hash），不存權杖原文；
-- - 30 分鐘內有效（expires_at）、只能用一次（used_at，用過時一併記下選好的門市 store）；
-- - 由開放 API 建立時以複合外鍵綁定建立它的 API 金鑰（金鑰刪除時一起刪除；撤銷或過期時連結
--   立即失效，由程式判斷）。由本系統畫面建立時 api_key_id 是 NULL、created_by 是操作的帳號。
-- logistics_account_id 是建立時選用的綠界物流帳號（電子地圖的表單以它的特店編號簽章）。
-- 過期與用過的列在同一家公司建立新連結時刪除，其餘由 Task 17 的保存期限清除。
CREATE TABLE cvs_map_session (
    workspace_id UUID NOT NULL REFERENCES workspace (id),
    id UUID NOT NULL,
    token_hash BYTEA NOT NULL UNIQUE CHECK (octet_length(token_hash) = 32),
    logistics_account_id UUID NOT NULL,
    sub_type TEXT NOT NULL CHECK (char_length(sub_type) BETWEEN 1 AND 20),
    return_url TEXT NOT NULL CHECK (char_length(return_url) BETWEEN 1 AND 2000),
    api_key_id UUID,
    created_by UUID,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ,
    store JSONB CHECK (store IS NULL OR jsonb_typeof(store) = 'object'),
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (workspace_id, id),
    FOREIGN KEY (workspace_id, logistics_account_id)
        REFERENCES logistics_account (workspace_id, id),
    FOREIGN KEY (workspace_id, api_key_id) REFERENCES api_key (workspace_id, id) ON DELETE CASCADE,
    CHECK ((used_at IS NULL) = (store IS NULL))
);
CREATE INDEX cvs_map_session_expires_idx ON cvs_map_session (workspace_id, expires_at);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS cvs_map_session;
-- +goose StatementEnd
