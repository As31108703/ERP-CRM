"""給其他子專案呼叫的零售介面（藍圖）。

- `unregistered_store_sales(db, company_id)`（子專案 4 的門市補登）：已過帳、
  `invoices_registered = false` 而且有 `rtl_store_sale_invoice` 的門市銷售單，
  `[(門市銷售單 id, [StoreSaleInvoice])]`，依營業日與建立順序；
- `record_invoice_registration(ctx, store_sale_id, result)`：處理器補登後寫回
  `invoices_registered = true`、`registered_invoice_nos`、`skipped_invoice_nos`
  （在呼叫方的命令交易內執行）。
"""

import uuid

from sqlalchemy import exists, select
from sqlmodel import Session

from src.modules.erp.common import docs
from src.modules.erp.retail import store_sales
from src.modules.erp.retail.entity import StoreSaleInvoiceRow, StoreSaleRow
from src.modules.erp.store_invoice_hooks import RegisterResult, StoreSaleInvoice
from src.platform.context import CommandContext

__all__ = ["record_invoice_registration", "unregistered_store_sales"]


def unregistered_store_sales(
    db: Session, company_id: uuid.UUID
) -> list[tuple[uuid.UUID, list[StoreSaleInvoice]]]:
    has_invoice = exists().where(
        StoreSaleInvoiceRow.workspace_id == StoreSaleRow.workspace_id,
        StoreSaleInvoiceRow.store_sale_id == StoreSaleRow.id,
    )
    stmt = (
        select(StoreSaleRow.id)
        .where(StoreSaleRow.workspace_id == company_id)
        .where(StoreSaleRow.status == docs.POSTED)
        .where(StoreSaleRow.invoices_registered.is_(False))  # type: ignore[attr-defined]
        .where(has_invoice)
        .order_by(StoreSaleRow.doc_date, StoreSaleRow.seq)
    )
    return [
        (sale_id, store_sales.invoices_of(db, company_id, sale_id))
        for sale_id in db.execute(stmt).scalars()
    ]


def record_invoice_registration(
    ctx: CommandContext, store_sale_id: uuid.UUID, result: RegisterResult
) -> None:
    store_sales.record_registration(ctx, store_sale_id, result)
