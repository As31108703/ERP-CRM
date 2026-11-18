-- +goose Up
-- +goose StatementBegin
-- 子專案 4 Task 7 修正（裁定 T7-c1）：財政部每個雙月期別分配字軌，同一個字軌號碼在不同期別可能
-- 再次出現，所以發票號碼在「公司＋期別」內唯一（撤回的發票從未開立，不占號碼）。期別與號碼在開立
-- 時一起寫入（einvoice_guard 只允許由 NULL 寫入一次）。
DROP INDEX einvoice_number_idx;
CREATE UNIQUE INDEX einvoice_number_idx
    ON einvoice (company_id, period, number)
    WHERE number IS NOT NULL AND status <> 'withdrawn';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：不同期別有相同號碼時，舊的「公司內唯一」索引建不起來；
-- 這時明確拒絕回退，不刪改發票。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM einvoice WHERE number IS NOT NULL AND status <> 'withdrawn'
        GROUP BY company_id, number HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION '不同期別有相同的發票號碼，不能回退到 000304';
    END IF;
END;
$$;
DROP INDEX einvoice_number_idx;
CREATE UNIQUE INDEX einvoice_number_idx
    ON einvoice (company_id, number)
    WHERE number IS NOT NULL AND status <> 'withdrawn';
-- +goose StatementEnd
