-- +goose Up
-- +goose StatementBegin
-- 進項憑證的「金額含稅」註記（子專案 3 Task 23a，Ruling T19-m4；法規待查證）：
-- 格式 22 裡，二聯式收銀機發票與交通票根只印含稅金額，媒體檔要寫含稅金額、稅額 0；
-- 其他載有稅額的憑證（例如水電費帳單）照未稅與稅額寫。註記是登錄時使用者勾選的事實，
-- 只有格式 22 可以是 true。費用單另存一份，確認時帶到它建立的進項憑證。
ALTER TABLE acc_input_doc
    ADD COLUMN amount_includes_tax BOOLEAN NOT NULL DEFAULT FALSE,
    ADD CONSTRAINT acc_input_doc_tax_included_22 CHECK (NOT amount_includes_tax OR format_code = '22');
ALTER TABLE acc_expense ADD COLUMN amount_includes_tax BOOLEAN NOT NULL DEFAULT FALSE;
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE acc_expense DROP COLUMN IF EXISTS amount_includes_tax;
ALTER TABLE acc_input_doc DROP CONSTRAINT IF EXISTS acc_input_doc_tax_included_22;
ALTER TABLE acc_input_doc DROP COLUMN IF EXISTS amount_includes_tax;
-- +goose StatementEnd
