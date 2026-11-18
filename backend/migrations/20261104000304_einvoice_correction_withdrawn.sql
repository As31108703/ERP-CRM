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
-- 只供開發環境回退（SP4 最終審查 M-7）：舊的 CHECK 沒有 withdrawn，已有撤回的紀錄時加不回去；
-- 這時明確拒絕回退（整個 down 在交易內，不會留下一半），不靜默改寫歷史紀錄。
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM einvoice_void WHERE status = 'withdrawn')
        OR EXISTS (SELECT 1 FROM einvoice_allowance WHERE status = 'withdrawn') THEN
        RAISE EXCEPTION '已有撤回（withdrawn）的作廢或折讓紀錄，不能回退到 000303';
    END IF;
END;
$$;
ALTER TABLE einvoice_void DROP CONSTRAINT einvoice_void_status_check;
ALTER TABLE einvoice_void ADD CONSTRAINT einvoice_void_status_check CHECK (
    status IN ('queued', 'issuing', 'done', 'rejected')
);
ALTER TABLE einvoice_allowance DROP CONSTRAINT einvoice_allowance_status_check;
ALTER TABLE einvoice_allowance ADD CONSTRAINT einvoice_allowance_status_check CHECK (
    status IN ('queued', 'issuing', 'issued', 'stored', 'rejected', 'void_pending', 'voided')
);
-- +goose StatementEnd
