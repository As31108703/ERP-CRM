"""訂金（子專案 2 §5.8、§5.12）：訂單登記「要先開訂金發票」的含稅金額。

- `register`：含稅元（整數，> 0；訂金合計不能超過訂單金額）以 `split_inclusive` 拆出未稅與稅額，
  稅別是訂單明細共同的稅別（混合時用 `taxable`）；寫一筆 `sal_deposit` 與 `kind="deposit"`、
  `source_kind="sales_order"` 的發票請求（同一個交易）。
- 狀態：`requested`（已送出請求）→ `issued`（子專案 4 回填發票號碼，Task 11 的回呼寫入）、
  `withdrawn`（訂單作廢時撤回）。出貨扣抵的未稅與稅額記在 `applied_net`、`applied_tax`（Task 11）。
- `withdraw_all`：訂單作廢時逐一撤回尚未開立的訂金請求；任何一筆來不及撤回 409
  `invoice_in_progress`（整個命令回滾）。
"""

import uuid
from typing import Any

from sqlalchemy import select

from src.core import clock
from src.core.problem import Problem
from src.core.tax import split_inclusive
from src.modules.erp import invoice_requests
from src.modules.erp.sales import lines as sl
from src.modules.erp.sales.entity import DepositRow, SalesLine, SalesOrderRow
from src.platform.context import CommandContext

REQUESTED = "requested"
ISSUED = "issued"
WITHDRAWN = "withdrawn"
TOTAL_MAX = 10**10


def _invalid(message: str) -> Problem:
    return Problem(422, "deposit_invalid", message)


def deposits_of(ctx: CommandContext, doc: SalesOrderRow) -> list[DepositRow]:
    stmt = (
        select(DepositRow)
        .where(DepositRow.workspace_id == doc.workspace_id, DepositRow.order_id == doc.id)
        .order_by(DepositRow.created_at, DepositRow.id)
    )
    return list(ctx.db.execute(stmt).scalars())


def _is_issued(row: DepositRow) -> bool:
    return row.status == ISSUED or (row.status != WITHDRAWN and row.invoice_no is not None)


def has_issued(ctx: CommandContext, doc: SalesOrderRow) -> bool:
    return any(_is_issued(r) for r in deposits_of(ctx, doc))


def _total(value: object) -> int:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= TOTAL_MAX:
        raise _invalid("訂金請輸入大於 0 的整數金額（含稅，元）")
    return value


def _buyer_name(ctx: CommandContext, doc: SalesOrderRow) -> str | None:
    if doc.invoice_title:
        return doc.invoice_title
    if doc.customer_id is not None:
        return sl.customer_names(ctx, {doc.customer_id}).get(doc.customer_id)
    return (doc.buyer or {}).get("name")


def register(
    ctx: CommandContext, doc: SalesOrderRow, value: object, rows: list[SalesLine], order_total: int
) -> DepositRow:
    total = _total(value)
    taken = sum(r.total for r in deposits_of(ctx, doc) if r.status != WITHDRAWN)
    if taken + total > order_total:
        raise _invalid(f"訂金合計不能超過訂單金額 {order_total} 元")
    tax_type = sl.common_tax_type(rows)
    net, tax, total = split_inclusive(total, tax_type)  # type: ignore[arg-type]
    buyer = doc.buyer or {}
    request = invoice_requests.create(
        ctx,
        kind="deposit",
        source_kind="sales_order",
        source_id=doc.id,
        source_doc_no=doc.doc_no,
        content={
            "channel_account_id": str(doc.channel_account_id) if doc.channel_account_id else None,
            "channel_order_no": doc.channel_order_no,
            "occurred_at": clock.iso(ctx.now),
            "buyer_tax_id": doc.buyer_tax_id,
            "buyer_name": _buyer_name(ctx, doc),
            "buyer_email": buyer.get("email"),
            "buyer_address": buyer.get("address"),
            "carrier_type": doc.carrier_type,
            "carrier_id_enc": doc.carrier_id_enc,
            "npoban": doc.npoban,
            "want_paper": doc.want_paper,
            "lines": [
                {
                    "item_id": None,
                    "description": "訂金",
                    "qty": "1",
                    "unit_price_minor": total * 100,
                    "tax_type": tax_type,
                    "amount": total,
                }
            ],
            "price_includes_tax": True,
            "net": net,
            "tax": tax,
            "total": total,
        },
    )
    row = DepositRow(
        workspace_id=doc.workspace_id,
        id=uuid.uuid4(),
        order_id=doc.id,
        tax_type=tax_type,
        net=net,
        tax=tax,
        total=total,
        request_id=request.id,
        status=REQUESTED,
        created_at=ctx.now,
    )
    ctx.db.add(row)
    ctx.db.flush()
    return row


def withdraw_all(ctx: CommandContext, doc: SalesOrderRow) -> None:
    company = ctx.require_workspace()
    for row in deposits_of(ctx, doc):
        if row.status != REQUESTED:
            continue
        request = invoice_requests.get(ctx.db, company.id, row.request_id)
        if invoice_requests.withdraw(ctx, request) == "too_late":
            raise Problem(
                409,
                "invoice_in_progress",
                "訂金發票正在開立中，暫時不能作廢訂單。請等發票開好後先作廢訂金發票，再作廢訂單",
            )
        row.status = WITHDRAWN
        ctx.db.add(row)
    ctx.db.flush()


def deposits_out(ctx: CommandContext, doc: SalesOrderRow) -> list[dict[str, Any]]:
    return [
        {
            "id": str(r.id),
            "tax_type": r.tax_type,
            "net": r.net,
            "tax": r.tax,
            "total": r.total,
            "request_id": r.request_id,
            "invoice_no": r.invoice_no,
            "invoice_date": r.invoice_date.isoformat() if r.invoice_date else None,
            "applied_net": r.applied_net,
            "applied_tax": r.applied_tax,
            "status": r.status,
        }
        for r in deposits_of(ctx, doc)
    ]
