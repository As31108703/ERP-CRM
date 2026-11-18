-- +goose Up
-- +goose StatementBegin
-- 子專案 4 Task 10：外部發票登錄（CSV、單張、門市銷售）。
-- - 外部登錄的發票一定有原本的發票種類（401 依它分列；沒有種類的外部發票會計入張數卻不計入任何
--   金額列）：電子發票、三聯式手開、電子計算機發票、三聯式收銀機、二聯式收銀機。
-- - 有號碼就一定有期別：號碼在「公司＋期別」內唯一（000305），沒有期別的號碼不受唯一索引保護。
-- - 門市銷售單作廢時依來源撤回它登錄的發票：以（公司, 來源種類, 來源 id）找外部發票。
-- - 門市銷售單記下略過登錄的發票的原因（修正回合 M-5）。
ALTER TABLE einvoice ADD CONSTRAINT einvoice_external_kind_check CHECK (
    external_kind IS NULL OR external_kind IN (
        'e_invoice', 'triplicate', 'computer', 'cash_register_triplicate', 'cash_register_duplicate'
    )
);
ALTER TABLE einvoice ADD CONSTRAINT einvoice_external_kind_required
    CHECK (origin <> 'external' OR external_kind IS NOT NULL);
ALTER TABLE einvoice ADD CONSTRAINT einvoice_number_period
    CHECK (number IS NULL OR period IS NOT NULL);
CREATE INDEX einvoice_external_source_idx
    ON einvoice (company_id, source_kind, source_id)
    WHERE origin = 'external';
-- 門市銷售單上略過登錄的發票號碼 → 原因代碼（處理器給的，例如 number_taken、
-- negative_tax_type_sum），給記帳士的待辦列出「沒有登錄的門市發票」與原因。
ALTER TABLE rtl_store_sale
    ADD COLUMN skipped_invoice_reasons JSONB NOT NULL DEFAULT '{}'::jsonb;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
-- 只供開發環境回退（SP4 最終審查 M-7）：外部登錄的發票仍留在 einvoice（000302 的 down 才會 drop），
-- 門市銷售單略過登錄的原因會遺失。
ALTER TABLE rtl_store_sale DROP COLUMN IF EXISTS skipped_invoice_reasons;
DROP INDEX IF EXISTS einvoice_external_source_idx;
ALTER TABLE einvoice DROP CONSTRAINT IF EXISTS einvoice_number_period;
ALTER TABLE einvoice DROP CONSTRAINT IF EXISTS einvoice_external_kind_required;
ALTER TABLE einvoice DROP CONSTRAINT IF EXISTS einvoice_external_kind_check;
-- +goose StatementEnd
