-- +goose Up
-- +goose StatementBegin
-- 正式版製造（子專案 2 §5.9）：委外加工精簡版。每家委外供應商一個協力廠倉（kind = 'subcontractor'），
-- 由委外工單下達時建立；發料到協力廠是自家倉 subcontract_out、協力廠倉 subcontract_in，
-- 完工入庫的倒扣料從協力廠倉扣。party_id 是供應商（crm_record）的 id。
ALTER TABLE inv_warehouse ADD COLUMN party_id UUID;
CREATE UNIQUE INDEX inv_warehouse_subcontractor_party_idx
    ON inv_warehouse (workspace_id, party_id)
    WHERE kind = 'subcontractor';
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS inv_warehouse_subcontractor_party_idx;
ALTER TABLE inv_warehouse DROP COLUMN IF EXISTS party_id;
-- +goose StatementEnd
