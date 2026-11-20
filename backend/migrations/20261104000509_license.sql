-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 15：自架版的授權狀態（`src/modules/license`，細部設計 §5.4.1）。
--
-- 整個系統只有一列（id = 1）：
-- - license_text：老闆在「系統授權」頁上傳的授權檔原文（簽章另以映像內嵌的公鑰驗證，
--   不是機密）；沒有上傳時為 NULL（可能改用 APP__LICENSE_FILE）。
-- - first_started_at：第一次啟動的時間，沒有授權時從這時起算 14 天試用。
-- - max_seen_at：看過的最晚時間（每日排程與啟動時更新）；目前時間比它早超過 48 小時時以它
--   判斷到期（時鐘倒退保護），不鎖死、不刪資料。
-- - last_verified_at：最近一次每日驗證的時間。
-- - audit_floor_id：維運人員重設時鐘（`state.reset_clock`）當下最大的 audit_log id；判斷看過的
--   最晚時間時只計入之後的稽核紀錄（之前時間在未來的紀錄不再計入）。
-- 沒有這一列時，試用起點改以公司建立時間與最早的稽核紀錄判斷（還沒有公司時視為試用中）。
CREATE TABLE license_state (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    license_text TEXT NULL,
    first_started_at TIMESTAMPTZ NULL,
    max_seen_at TIMESTAMPTZ NULL,
    last_verified_at TIMESTAMPTZ NULL,
    uploaded_by UUID NULL REFERENCES account (id) ON DELETE SET NULL,
    uploaded_at TIMESTAMPTZ NULL,
    audit_floor_id BIGINT NULL
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS license_state;
-- +goose StatementEnd
