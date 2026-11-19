-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 3：資料搬遷（「從舊系統搬資料」精靈）的每家公司一列設定。
-- 開帳日本身存在子專案 2 的 erp_company_setting.opening_date，這裡只記開帳狀態：
-- not_started → in_progress（第一批搬遷資料寫入）→ completed（完成開帳）；重新開帳回到
-- in_progress、reopened_count + 1。skipped 是使用者按「我沒有這類資料，略過」的搬遷種類。
CREATE TABLE mig_settings (
    company_id UUID PRIMARY KEY REFERENCES workspace (id) ON DELETE CASCADE,
    opening_status TEXT NOT NULL DEFAULT 'not_started'
        CHECK (opening_status IN ('not_started', 'in_progress', 'completed')),
    completed_at TIMESTAMPTZ,
    completed_by UUID,
    reopened_count INT NOT NULL DEFAULT 0 CHECK (reopened_count >= 0),
    skipped TEXT[] NOT NULL DEFAULT '{}',
    row_version INT NOT NULL DEFAULT 1 CHECK (row_version >= 1)
);

-- backfill:begin
-- 這個 migration 之前建立的公司（開發與試營運資料）視為已完成開帳（計畫裁定 12），
-- 上線瞬間不會被開帳月的月結與成本結算前置條件擋下；completed_by 為空
INSERT INTO mig_settings (company_id, opening_status, completed_at)
SELECT id, 'completed', now()
FROM workspace
WHERE tax_id IS NOT NULL
ON CONFLICT (company_id) DO NOTHING;
-- backfill:end
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS mig_settings;
-- +goose StatementEnd
