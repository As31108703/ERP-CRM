-- +goose Up
-- +goose StatementBegin
-- 子專案 5 上線前就存在的正式公司（有統一編號、沒有 session_id）只要啟用了 sales，就依序加入
-- channels、logistics、developer（放在最後）；另外啟用了 accounting 的再加入 settlement_inbox。
-- 模擬工作區不受影響。可重複執行：已有的模組不再加入。
UPDATE workspace
SET modules = array_append(modules, 'channels')
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'sales' = ANY (modules)
    AND NOT ('channels' = ANY (modules));

UPDATE workspace
SET modules = array_append(modules, 'logistics')
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'sales' = ANY (modules)
    AND NOT ('logistics' = ANY (modules));

UPDATE workspace
SET modules = array_append(modules, 'developer')
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'sales' = ANY (modules)
    AND NOT ('developer' = ANY (modules));

UPDATE workspace
SET modules = array_append(modules, 'settlement_inbox')
WHERE session_id IS NULL
    AND tax_id IS NOT NULL
    AND 'sales' = ANY (modules)
    AND 'accounting' = ANY (modules)
    AND NOT ('settlement_inbox' = ANY (modules));
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退：從所有公司的模組移除這四個模組，舊版程式不認得它們。
UPDATE workspace SET modules = array_remove(
    array_remove(array_remove(array_remove(modules, 'settlement_inbox'), 'developer'),
        'logistics'),
    'channels'
);
-- +goose StatementEnd
