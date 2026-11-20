"""電子發票：當事人資料的來源（子專案 6 Task 20，preflight R-44）。

- 個資欄位以 `audit.register_table(..., personal=PERSONAL)` 宣告（買方姓名、Email、地址與載具；
  統一編號是營業人的識別，不是個人資料）。不記錄欄位差異（`fields` 為空），只宣告個資。
- 查找：請求是前面找到的發票請求、來源是前面找到的訂單或出貨單，或買方 Email、統一編號相符，
  或紀錄編號（id 或發票號碼）。帳務單據（`voucher`）：停止利用時內容不改，只限制顯示並登記保存
  期滿清除：發票的個資欄位，與它的註銷重開紀錄（`einvoice_void.corrections`）中同名的鍵。
"""

import uuid
from typing import Any

from sqlalchemy import text
from sqlmodel import Session

from src.core import clock
from src.modules.einvoice.entity import EinvoiceRow, EinvoiceVoidRow
from src.modules.privacy import sources
from src.platform import audit

SOURCE = "einvoice"
TABLE = EinvoiceRow.__tablename__
VOID_TABLE = EinvoiceVoidRow.__tablename__
PERSONAL = frozenset({"buyer_name", "buyer_email", "buyer_address", "carrier_id_enc"})
_MATCH = {
    "email": "lower(btrim(i.buyer_email)) = :v",
    "tax_id": "i.buyer_tax_id = :v",
    "record_id": "(i.id::text = :v OR i.number = :v)",
}

audit.register_table(TABLE, (), personal=PERSONAL)


def find(
    db: Session, company_id: uuid.UUID, key: sources.SubjectKey, prior: list[sources.Hit]
) -> list[sources.Hit]:
    conds = [
        "i.request_id::text = ANY(CAST(:requests AS text[]))",
        "i.source_id::text = ANY(CAST(:docs AS text[]))",
    ]
    if (match := _MATCH.get(key.kind)) is not None:
        conds.append(match)
    docs = sources.ids_of(prior, "sal_order") + sources.ids_of(prior, "sal_shipment")
    rows = db.execute(
        text(
            "SELECT i.id, i.number, i.source_doc_no, i.issued_at, i.created_at FROM einvoice i "
            f"WHERE i.company_id = :c AND ({' OR '.join(conds)}) ORDER BY i.created_at, i.id "
            "LIMIT 500"
        ),
        {
            "c": company_id,
            "v": key.value,
            "requests": sources.ids_of(prior, "evt_invoice_request"),
            "docs": docs,
        },
    ).all()
    return [
        sources.Hit(
            source=SOURCE,
            label="電子發票",
            target_table=TABLE,
            target_id=str(r.id),
            display=r.number or r.source_doc_no or "",
            record_class="voucher",
            doc_date=(r.issued_at or r.created_at).astimezone(clock.TAIPEI).date(),
        )
        for r in rows
    ]


def retain(db: Session, company_id: uuid.UUID, hit: sources.Hit) -> list[sources.RetainTarget]:
    row = sources.fetch_row(db, TABLE, "id", "company_id", company_id, hit.target_id)
    if row is None:
        return []
    out = [sources.personal_target(TABLE, hit.target_id, row)]
    voids = db.execute(
        text(
            "SELECT id, corrections FROM einvoice_void WHERE company_id = :c "
            "AND invoice_id = :i AND corrections IS NOT NULL ORDER BY created_at, id"
        ),
        {"c": company_id, "i": uuid.UUID(hit.target_id)},
    ).all()
    personal = audit.personal_columns(TABLE)
    for void in voids:
        corrections: dict[str, Any] = void.corrections or {}
        keys = sorted(
            f"corrections.{k}"
            for k, v in corrections.items()
            if k in personal and isinstance(v, str) and v
        )
        if keys:
            out.append(sources.RetainTarget(VOID_TABLE, str(void.id), (), tuple(keys)))
    return out


sources.register_source(
    SOURCE,
    find,
    label="電子發票",
    record_class="voucher",
    order=60,
    table=TABLE,
    retain=retain,
    link="/erp/einvoice/invoices/{id}",
)
