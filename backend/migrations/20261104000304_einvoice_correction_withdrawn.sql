-- +goose Up
-- +goose StatementBegin
-- 子專案 4 Task 5 修正（裁定 R-14 補充）：退回（調整請求）建立的折讓或作廢紀錄全部都是
-- 「確定沒有開出」的 rejected（needs_query = false）時，退回單可以作廢，這些紀錄改為 withdrawn
-- （留著當歷史，不計入已折讓金額）。作廢紀錄在送出前發現已過作廢期限、改開折讓時也改為 withdrawn。
ALTER TABLE einvoice_allowance DROP CONSTRAINT einvoice_allowance_status_check;
ALTER TABLE einvoice_allowance ADD CONSTRAINT einvoice_allowance_status_check CHECK (
    status IN (
        'queued', 'issuing', 'issued', 'stored', 'rejected', 'void_pending', 'voided', 'withdrawn'
    )
);
ALTER TABLE einvoice_void DROP CONSTRAINT einvoice_void_status_check;
ALTER TABLE einvoice_void ADD CONSTRAINT einvoice_void_status_check CHECK (
    status IN ('queued', 'issuing', 'done', 'rejected', 'withdrawn')
);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
ALTER TABLE einvoice_void DROP CONSTRAINT einvoice_void_status_check;
ALTER TABLE einvoice_void ADD CONSTRAINT einvoice_void_status_check CHECK (
    status IN ('queued', 'issuing', 'done', 'rejected')
);
ALTER TABLE einvoice_allowance DROP CONSTRAINT einvoice_allowance_status_check;
ALTER TABLE einvoice_allowance ADD CONSTRAINT einvoice_allowance_status_check CHECK (
    status IN ('queued', 'issuing', 'issued', 'stored', 'rejected', 'void_pending', 'voided')
);
-- +goose StatementEnd
