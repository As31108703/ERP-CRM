-- +goose Up
-- +goose StatementBegin
-- 子專案 4 上線前就存在的正式公司（有統一編號、沒有 session_id）只要啟用了 sales，就加入
-- einvoice 模組（放在最後），並補建電子發票設定列（尚未設定、出貨時自動開立、預設使用
-- 加值中心會員載具）。之後建立的公司由建立公司的掛鉤 "einvoice.settings" 寫入設定列。
-- 模擬工作區不受影響。可重複執行：已有 einvoice 的公司不再加入，已有設定列的不再新增。
UPDATE workspace
SET modules = array_append(modules, 'einvoice')
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'sales' = ANY (modules)
    AND NOT ('einvoice' = ANY (modules));

INSERT INTO einvoice_setting (company_id)
SELECT id
FROM workspace
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'einvoice' = ANY (modules)
ON CONFLICT (company_id) DO NOTHING;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：從所有公司的模組移除 einvoice，舊版程式不認得這個模組。
-- 設定列保留（設定列不能刪除；000302 的 down 會整張表 drop）。正式環境已開立發票後不可回退：
-- 移除模組會讓已開立的發票看不到。
UPDATE workspace SET modules = array_remove(modules, 'einvoice')
WHERE 'einvoice' = ANY (modules);
-- +goose StatementEnd
