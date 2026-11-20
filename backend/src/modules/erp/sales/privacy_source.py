"""訂單、出貨單與發票請求：當事人資料的來源（子專案 6 Task 20，preflight R-44）。

全部是帳務單據（`voucher`）：停止利用時內容不改，只限制顯示並登記保存期滿清除。
- 訂單（`sal_order`）：買方 Email、手機、統一編號相符，或客戶是前面找到的客戶，或紀錄編號
  （id 或單號）。保存期滿清除的位置依 `orders.PERSONAL`（買方快照與載具）的宣告。
- 出貨單（`sal_shipment`）：來自前面找到的訂單或客戶，或紀錄編號。沒有自己的個資欄位
  （買方名稱來自訂單），只限制顯示。
- 發票請求（`evt_invoice_request`）：來源是前面找到的訂單或出貨單，或內容的買方 Email、統一
  編號相符，或紀錄編號；保存期滿清除 `invoice_requests.PERSONAL_CONTENT_KEYS`。
訂單也是「顯示完整個資」的目標（`sales_order`，買方電話與地址）。
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.erp import invoice_requests
from src.modules.privacy import mask, sources

ORDER_TABLE = "sal_order"
SHIPMENT_TABLE = "sal_shipment"
REQUEST_TABLE = "evt_invoice_request"
_RECORD = "(o.id::text = :v OR upper(o.doc_no) = :v)"
_ORDER_MATCH = {
    "email": "lower(btrim(o.buyer ->> 'email')) = :v",
    "phone": sources.phone_sql("o.buyer ->> 'phone'") + " = :v",
    "tax_id": "o.buyer_tax_id = :v",
    "record_id": _RECORD,
}
_REQUEST_MATCH = {
    "email": "lower(btrim(r.content ->> 'buyer_email')) = :v",
    "tax_id": "r.content ->> 'buyer_tax_id' = :v",
    "record_id": "(r.id::text = :v OR upper(r.source_doc_no) = :v OR r.invoice_no = :v)",
}


def _hits(rows: Any, label: str, table: str) -> list[sources.Hit]:
    return [
        sources.Hit(
            source=f"sales.{table}",
            label=label,
            target_table=table,
            target_id=str(r.id),
            display=r.doc_no,
            record_class="voucher",
            doc_date=r.doc_date,
        )
        for r in rows
    ]


def find_orders(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    conds = ["o.customer_id::text = ANY(CAST(:customers AS text[]))"]
    if (match := _ORDER_MATCH.get(key.kind)) is not None:
        conds.append(match)
    rows = db.execute(
        text(
            "SELECT o.id, o.doc_no, o.doc_date FROM sal_order o WHERE o.workspace_id = :c "
            f"AND ({' OR '.join(conds)}) ORDER BY o.doc_date, o.doc_no LIMIT 500"
        ),
        {"c": company_id, "v": key.value, "customers": sources.ids_of(prior, "crm_record")},
    ).all()
    return _hits(rows, "訂單", ORDER_TABLE)


def find_shipments(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    conds = [
        "o.order_id::text = ANY(CAST(:orders AS text[]))",
        "o.customer_id::text = ANY(CAST(:customers AS text[]))",
    ]
    if key.kind == "record_id":
        conds.append(_RECORD)
    rows = db.execute(
        text(
            "SELECT o.id, o.doc_no, o.doc_date FROM sal_shipment o WHERE o.workspace_id = :c "
            f"AND ({' OR '.join(conds)}) ORDER BY o.doc_date, o.doc_no LIMIT 500"
        ),
        {
            "c": company_id,
            "v": key.value,
            "orders": sources.ids_of(prior, ORDER_TABLE),
            "customers": sources.ids_of(prior, "crm_record"),
        },
    ).all()
    return _hits(rows, "出貨單", SHIPMENT_TABLE)


def find_requests(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    conds = ["r.source_id::text = ANY(CAST(:docs AS text[]))"]
    if (match := _REQUEST_MATCH.get(key.kind)) is not None:
        conds.append(match)
    docs = sources.ids_of(prior, ORDER_TABLE) + sources.ids_of(prior, SHIPMENT_TABLE)
    rows = db.execute(
        text(
            "SELECT r.id, r.source_doc_no, r.invoice_no, r.invoice_date, r.created_at "
            "FROM evt_invoice_request r WHERE r.company_id = :c "
            f"AND ({' OR '.join(conds)}) ORDER BY r.id LIMIT 500"
        ),
        {"c": company_id, "v": key.value, "docs": docs},
    ).all()
    out = []
    for r in rows:
        day: date = r.invoice_date or r.created_at.astimezone(clock.TAIPEI).date()
        out.append(
            sources.Hit(
                source="sales.invoice_request",
                label="發票請求",
                target_table=REQUEST_TABLE,
                target_id=str(r.id),
                display=r.invoice_no or r.source_doc_no,
                record_class="voucher",
                doc_date=day,
            )
        )
    return out


def retain_order(
    db: Session, company_id: uuid.UUID, hit: sources.Hit
) -> list[sources.RetainTarget]:
    row = sources.fetch_row(db, ORDER_TABLE, "id", "workspace_id", company_id, hit.target_id)
    if row is None:
        return []
    return [sources.personal_target(ORDER_TABLE, hit.target_id, row)]


def retain_request(
    db: Session, company_id: uuid.UUID, hit: sources.Hit
) -> list[sources.RetainTarget]:
    row = sources.fetch_row(db, REQUEST_TABLE, "id", "company_id", company_id, hit.target_id)
    if row is None:
        return []
    content = row.get("content") or {}
    keys = sorted(
        f"content.{k}"
        for k in invoice_requests.PERSONAL_CONTENT_KEYS
        if isinstance(content.get(k), str) and content.get(k)
    )
    return [sources.RetainTarget(REQUEST_TABLE, hit.target_id, (), tuple(keys))]


sources.register_source(
    f"sales.{ORDER_TABLE}",
    find_orders,
    label="訂單",
    record_class="voucher",
    order=40,
    table=ORDER_TABLE,
    company_column="workspace_id",
    retain=retain_order,
    link="/erp/sales/orders/{id}",
)
sources.register_source(
    f"sales.{SHIPMENT_TABLE}",
    find_shipments,
    label="出貨單",
    record_class="voucher",
    order=45,
    table=SHIPMENT_TABLE,
    company_column="workspace_id",
    link="/erp/sales/shipments/{id}",
)
sources.register_source(
    "sales.invoice_request",
    find_requests,
    label="發票請求",
    record_class="voucher",
    order=50,
    table=REQUEST_TABLE,
    retain=retain_request,
)
mask.register_reveal("sales_order", ORDER_TABLE, "sales:read", company_column="workspace_id")
