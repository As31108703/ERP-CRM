-- +goose Up
-- +goose StatementBegin
-- 子專案 4 最終審查 M-1：折讓與作廢紀錄的最後防線，比照發票的 einvoice_guard（000302）。
-- 401 直接讀折讓的金額與稅別，發票表有完整的防護，折讓與作廢紀錄之前只有禁止刪除。
--
-- 折讓（einvoice_allowance）：
-- - 建立後就不能改：原發票、折讓單號、來源（種類、id、發票請求）、稅別、金額、稅額、合計、原因
--   （程式只在建立時寫入；要更正請作廢後重新開立）；
-- - 開立時間、期別與加值中心的折讓單號只能由 NULL 寫入一次（開立結果或人工確認已開立時寫入）；
-- - 已開立（有開立時間）的折讓不能退回 queued、issuing、rejected、withdrawn（作廢被退件時回到
--   issued 或 stored）；已作廢、已撤回的折讓不能再改變狀態。
-- 折讓明細（einvoice_allowance_line）：不能修改；只能在所屬折讓第一次排入送出之前新增
-- （send_generation = 0，與折讓同一個交易建立）。刪除已由 000302 拒絕。
-- 作廢紀錄（einvoice_void）：
-- - 建立後不能改：發票、種類、原因、申請人、發票請求、更正欄位；完成時間只能寫入一次；
-- - 已完成（done）、已撤回（withdrawn）的紀錄不能再改變狀態；被退件（rejected）的只能改成
--   withdrawn（退回單作廢時撤回，裁定 R-14 補充）。
-- 只鎖業務欄位，送出狀態的欄位（needs_query、send_generation、attempts、錯誤訊息、存證與掃描
-- 時間、row_version、updated_at）不受限制。
CREATE FUNCTION einvoice_allowance_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'allowance_number', 'source_kind', 'source_id', 'request_id',
        'tax_type', 'amount', 'tax_amount', 'total', 'reason', 'created_at'
    ];
    col TEXT;
BEGIN
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '折讓單建立後不能修改金額、稅別、原發票或來源，請作廢後重新開立'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF (OLD.issued_at IS NOT NULL AND NEW.issued_at IS DISTINCT FROM OLD.issued_at)
        OR (OLD.period IS NOT NULL AND NEW.period IS DISTINCT FROM OLD.period)
        OR (OLD.provider_allowance_no IS NOT NULL
            AND NEW.provider_allowance_no IS DISTINCT FROM OLD.provider_allowance_no) THEN
        RAISE EXCEPTION '折讓單的開立時間、期別與加值中心折讓單號寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('voided', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已作廢或已撤回的折讓單不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.issued_at IS NOT NULL
        AND NEW.status IN ('queued', 'issuing', 'rejected', 'withdrawn') THEN
        RAISE EXCEPTION '已開立的折讓單不能退回尚未開立的狀態，請以作廢更正'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER einvoice_allowance_guard
    BEFORE UPDATE ON einvoice_allowance
    FOR EACH ROW EXECUTE FUNCTION einvoice_allowance_guard();

CREATE FUNCTION einvoice_allowance_line_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    generation INT;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION '折讓單明細不能修改，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT send_generation INTO generation FROM einvoice_allowance WHERE id = NEW.allowance_id;
    IF generation IS NULL OR generation <> 0 THEN
        RAISE EXCEPTION '已送出的折讓單不能新增明細，請作廢後重新開立'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER einvoice_allowance_line_guard
    BEFORE INSERT OR UPDATE ON einvoice_allowance_line
    FOR EACH ROW EXECUTE FUNCTION einvoice_allowance_line_guard();

CREATE FUNCTION einvoice_void_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    locked TEXT[] := ARRAY[
        'company_id', 'invoice_id', 'kind', 'reason', 'requested_by', 'request_id', 'corrections',
        'created_at'
    ];
    col TEXT;
BEGIN
    FOREACH col IN ARRAY locked LOOP
        IF (to_jsonb(NEW) -> col) IS DISTINCT FROM (to_jsonb(OLD) -> col) THEN
            RAISE EXCEPTION '作廢或註銷的紀錄建立後不能修改發票、種類、原因或更正內容'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END LOOP;
    IF OLD.done_at IS NOT NULL AND NEW.done_at IS DISTINCT FROM OLD.done_at THEN
        RAISE EXCEPTION '作廢或註銷的完成時間寫入後不能修改'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status IN ('done', 'withdrawn') AND NEW.status IS DISTINCT FROM OLD.status THEN
        RAISE EXCEPTION '已完成或已撤回的作廢、註銷紀錄不能再改變狀態'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.status = 'rejected' AND NEW.status NOT IN ('rejected', 'withdrawn') THEN
        RAISE EXCEPTION '被退回的作廢、註銷紀錄不能重新送出，請重新申請作廢或註銷'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER einvoice_void_guard
    BEFORE UPDATE ON einvoice_void
    FOR EACH ROW EXECUTE FUNCTION einvoice_void_guard();
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TRIGGER IF EXISTS einvoice_void_guard ON einvoice_void;
DROP TRIGGER IF EXISTS einvoice_allowance_line_guard ON einvoice_allowance_line;
DROP TRIGGER IF EXISTS einvoice_allowance_guard ON einvoice_allowance;
DROP FUNCTION IF EXISTS einvoice_void_guard();
DROP FUNCTION IF EXISTS einvoice_allowance_line_guard();
DROP FUNCTION IF EXISTS einvoice_allowance_guard();
-- +goose StatementEnd
