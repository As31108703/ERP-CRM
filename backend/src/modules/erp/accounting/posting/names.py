"""呼叫入帳規則前查好的資料（規則本身不讀資料庫）。

- `resolve(db, company_id, event) -> dict[str, str]`：摘要用的名稱。鍵：`supplier`、`customer`
  （`crm_record.name`）、`channel`（通路帳號的顯示名稱）、`warehouse`（門市／倉庫名稱）、
  `shipment_no`（銷貨退回的原出貨單號）、`order_no`（訂單單號）。查不到的鍵不放。
- `extra(db, company_id, event) -> dict[str, Any]`：規則需要的其他資料：官網已收款的出貨要顯示的
  `payment_note`（訂單上的收款備註）；月底成本結算（`cost.period_closed`）的 `labor_weights`、
  `overhead_weights`、`account_names`（`conversion.rule_extra`，該月直接人工與製造費用各科目的
  發生額與科目名稱）；電子發票的開立與折讓（`rules.INVOICE_EVENTS`）的 `invoice_source_kind`
  （發票的 `source_kind`）、`buyer_has_tax_id`，以及買方統編等於客戶統編（交易資料
  `party_trade_profile.tax_id`，同一家公司的客戶統編不重複）時的 `customer_id`、`customer_name`、
  `customer_terms`（`{kind, terms_days}`，算到期日）。以統編這個權威鍵查，不比對名稱。折讓另外帶
  `invoice_posting`：那張發票最近一筆 `invoice.issued` 的入帳狀態（`posted|skipped|failed`；
  還沒有入帳紀錄時 `missing`，沒有開立事件時 None）。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.posting import conversion, rules
from src.platform.events import BusinessEventRow

_LOOKUPS: tuple[tuple[str, str, str], ...] = (
    ("supplier", "supplier_id", "SELECT name FROM crm_record WHERE workspace_id = :c AND id = :i"),
    ("customer", "customer_id", "SELECT name FROM crm_record WHERE workspace_id = :c AND id = :i"),
    (
        "channel",
        "channel_account_id",
        "SELECT display_name FROM sal_channel_account WHERE company_id = :c AND id = :i",
    ),
    (
        "warehouse",
        "warehouse_id",
        "SELECT name FROM inv_warehouse WHERE workspace_id = :c AND id = :i",
    ),
    (
        "shipment_no",
        "shipment_id",
        "SELECT doc_no FROM sal_shipment WHERE workspace_id = :c AND id = :i",
    ),
    ("order_no", "order_id", "SELECT doc_no FROM sal_order WHERE workspace_id = :c AND id = :i"),
)


def _uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def resolve(db: Session, company_id: uuid.UUID, event: BusinessEventRow) -> dict[str, str]:
    payload = event.payload if isinstance(event.payload, dict) else {}
    out: dict[str, str] = {}
    for name, key, sql in _LOOKUPS:
        ref = _uuid(payload.get(key))
        if ref is None:
            continue
        value = db.execute(text(sql), {"c": company_id, "i": ref}).scalar()
        if isinstance(value, str) and value:
            out[name] = value
    return out


def extra(db: Session, company_id: uuid.UUID, event: BusinessEventRow) -> dict[str, Any]:
    payload = event.payload if isinstance(event.payload, dict) else {}
    out: dict[str, Any] = {}
    order_id = _uuid(payload.get("order_id"))
    if payload.get("payment_status") == "paid" and order_id is not None:
        note = db.execute(
            text("SELECT payment_note FROM sal_order WHERE workspace_id = :c AND id = :i"),
            {"c": company_id, "i": order_id},
        ).scalar()
        if isinstance(note, str) and note:
            out["payment_note"] = note
    yyyymm = payload.get("yyyymm")
    if event.event_type == conversion.COST_CLOSED and isinstance(yyyymm, str):
        out.update(conversion.rule_extra(db, company_id, yyyymm))
    invoice_id = _uuid(payload.get("invoice_id"))
    if event.event_type in rules.INVOICE_EVENTS and invoice_id is not None:
        out.update(_invoice_extra(db, company_id, invoice_id))
        if event.event_type == rules.ALLOWANCE_ISSUED:
            out["invoice_posting"] = _issued_posting(db, company_id, invoice_id)
    return out


_ISSUED_POSTING = text(
    "SELECT COALESCE(l.status, 'missing') FROM evt_business_event e"
    " LEFT JOIN acc_posting_log l ON l.event_id = e.id"
    " WHERE e.company_id = :c AND e.event_type = :t AND e.doc_kind = :k AND e.doc_id = :i"
    " ORDER BY e.id DESC LIMIT 1"
)


def _issued_posting(db: Session, company_id: uuid.UUID, invoice_id: uuid.UUID) -> str | None:
    value = db.execute(
        _ISSUED_POSTING,
        {
            "c": company_id,
            "t": rules.INVOICE_ISSUED,
            "k": rules.INVOICE_DOC_KIND,
            "i": invoice_id,
        },
    ).scalar()
    return value if isinstance(value, str) else None


_INVOICE = text("SELECT source_kind, buyer_tax_id FROM einvoice WHERE company_id = :c AND id = :i")
_CUSTOMER_BY_TAX_ID = text(
    "SELECT p.party_id, p.payment_terms, p.terms_days, r.name FROM party_trade_profile p"
    " JOIN crm_record r ON r.workspace_id = p.company_id AND r.id = p.party_id"
    " WHERE p.company_id = :c AND p.collection = 'customers' AND p.tax_id = :t"
    " ORDER BY r.archived_at NULLS FIRST, p.created_at LIMIT 1"
)


def _invoice_extra(db: Session, company_id: uuid.UUID, invoice_id: uuid.UUID) -> dict[str, Any]:
    invoice = db.execute(_INVOICE, {"c": company_id, "i": invoice_id}).first()
    if invoice is None:
        return {}
    out: dict[str, Any] = {
        "invoice_source_kind": invoice.source_kind,
        "buyer_has_tax_id": bool(invoice.buyer_tax_id),
    }
    if not invoice.buyer_tax_id:
        return out
    customer = db.execute(_CUSTOMER_BY_TAX_ID, {"c": company_id, "t": invoice.buyer_tax_id}).first()
    if customer is not None:
        out["customer_id"] = str(customer.party_id)
        out["customer_name"] = customer.name
        out["customer_terms"] = {"kind": customer.payment_terms, "terms_days": customer.terms_days}
    return out
