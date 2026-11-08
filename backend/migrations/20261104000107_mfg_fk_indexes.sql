-- +goose Up
-- +goose StatementBegin
-- 製造單據參照欄位的索引（子專案 2B 最終審查 M7）：修改工單草稿的用料時會刪除 mfg_wo_material
-- 的列，外鍵檢查要找出參照它的領料、退料明細；刪除 BOM 時同樣要找參照它的工單。
-- 沒有索引時這些檢查會掃描整張明細表（跨所有公司）。
CREATE INDEX mfg_issue_line_material_idx ON mfg_issue_line (workspace_id, wo_material_id);
CREATE INDEX mfg_material_return_line_material_idx
    ON mfg_material_return_line (workspace_id, wo_material_id);
CREATE INDEX mfg_work_order_bom_idx ON mfg_work_order (workspace_id, bom_id);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP INDEX IF EXISTS mfg_work_order_bom_idx;
DROP INDEX IF EXISTS mfg_material_return_line_material_idx;
DROP INDEX IF EXISTS mfg_issue_line_material_idx;
-- +goose StatementEnd
