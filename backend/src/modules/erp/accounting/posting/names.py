"""呼叫入帳規則前查好的資料（規則本身不讀資料庫）。

- `resolve(db, company_id, event) -> dict[str, str]`：摘要用的名稱。鍵：`supplier`、`customer`
  （`crm_record.name`）、`channel`（通路帳號的顯示名稱）、`warehouse`（門市／倉庫名稱）、
  `shipment_no`（銷貨退回的原出貨單號）、`order_no`（訂單單號）。查不到的鍵不放。
- `extra(db, company_id, event) -> dict[str, Any]`：規則需要的其他資料：官網已收款的出貨要顯示的
  `payment_note`（訂單上的收款備註）；月底成本結算（`cost.period_closed`）的 `labor_weights`、
  `overhead_weights`、`account_names`（`conversion.rule_extra`，該月直接人工與製造費用各科目的
  發生額與科目名稱）。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.modules.erp.accounting.posting import conversion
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
    return out
