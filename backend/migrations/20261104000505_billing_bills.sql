-- +goose Up
-- +goose StatementBegin
-- 子專案 6 Task 9：訂閱費帳單（細部設計 §5.5.4）。
--
-- - billing_bill：平台層資料表（不屬於任何公司的範圍）。每一期一張：同一家公司、同一個
--   `period_start` 在未作廢的帳單中唯一（作廢後可以重開）。金額是整數元（`amount_net` 未稅、
--   `tax` 依 `core/tax.py` 5% 計算、`total` 含稅），與營運公司出貨單的金額相同。
-- - `operator_company_id`、`operator_order_id`、`operator_sales_doc_id`：在營運公司開出的訂單與
--   出貨單（出貨單過帳寫入 `sale` 發票請求，子專案 4 照一般流程開立 B2B 發票）。
-- - `einvoice_no`：只是快取（計畫裁定 27），讀取時以營運公司出貨單的發票號碼為準。
-- - `settlement_event_id`：最後處理的沖帳事件（`arap.*`），較舊的事件不會蓋掉較新的結果。
-- - 公司刪除（Task 10）時保留：這是我們自己的帳務憑證，所以外鍵不連動刪除。
CREATE TABLE billing_bill (
    id UUID PRIMARY KEY,
    company_id UUID NOT NULL REFERENCES workspace (id),
    period_start DATE NOT NULL,
    period_end DATE NOT NULL CHECK (period_end > period_start),
    plan_code TEXT NOT NULL REFERENCES billing_plan (code),
    cycle TEXT NOT NULL CHECK (cycle IN ('monthly', 'yearly')),
    extra_seats INT NOT NULL DEFAULT 0 CHECK (extra_seats >= 0),
    lines JSONB NOT NULL,
    amount_net INT NOT NULL CHECK (amount_net > 0),
    tax INT NOT NULL CHECK (tax >= 0),
    total INT NOT NULL CHECK (total = amount_net + tax),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'paid', 'void')),
    due_date DATE NOT NULL,
    paid_at TIMESTAMPTZ,
    payment_ref TEXT,
    einvoice_no TEXT,
    operator_company_id UUID NOT NULL,
    operator_order_id UUID,
    operator_sales_doc_id UUID,
    settlement_event_id BIGINT,
    issued_at TIMESTAMPTZ NOT NULL,
    voided_at TIMESTAMPTZ,
    voided_reason TEXT,
    updated_at TIMESTAMPTZ NOT NULL,
    CHECK ((status = 'paid') = (paid_at IS NOT NULL)),
    CHECK ((status = 'void') = (voided_at IS NOT NULL AND voided_reason IS NOT NULL))
);

CREATE UNIQUE INDEX billing_bill_period_idx ON billing_bill (company_id, period_start)
    WHERE status <> 'void';
-- 沖帳事件以營運公司的出貨單找帳單
CREATE INDEX billing_bill_sales_doc_idx ON billing_bill (operator_company_id, operator_sales_doc_id);
CREATE INDEX billing_bill_company_idx ON billing_bill (company_id, period_start DESC);
-- +goose StatementEnd

-- +goose Down
-- +goose StatementBegin
DROP TABLE IF EXISTS billing_bill;
-- +goose StatementEnd
