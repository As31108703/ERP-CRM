"""平台訂單與子專案 2 的同步（細部設計 §5.6 第 4 步、§5.8）。

`apply(ctx, row, order, account) -> SyncResult` 依平台狀態決定要對銷售訂單做什麼：

- 還沒有銷售訂單：
  - `pending_payment`、`cancelled` → 不建立（未付款的訂單常被取消，保留庫存會誤導可賣量）；
  - `unknown` → 不建立，待處理 `unknown_status {status_raw}`；
  - `return_requested` → 不建立，待處理 `return_requested`；
  - `awaiting_shipment` 或更後面（`shipped`、`delivered`、`completed`）→ 發票責任取自
    `einvoice.api.responsibility`（公司沒有 einvoice 時它回 `merchant`）→
    `create_channel_order(ctx, to_channel_order(...), confirm=True)`；`missing` 不為空 →
    `sku_unknown`；記下 `sales_order_id` 與 `accepted_money_digest = money_digest`。已出貨類的
    狀態接著自動出貨（見下）。
- 已有銷售訂單：
  - `unknown` → `unknown_status`；
  - `cancelled` → 銷售訂單還沒作廢時 `cancel_channel_order(..., reason="平台訂單已取消")`；
    409 `already_shipped` → `cancelled_after_shipped`。取消先於金額檢查：平台取消時常把金額
    歸零，不能因此卡在「金額改變」而沒有作廢；
  - `money_digest != accepted_money_digest` → `amount_changed_after_accept`，不呼叫子專案 2；
  - `shipped`／`delivered`／`completed` 而銷售訂單還有沒出的數量 → `ship_order(ctx, order_id,
    doc_date=台北今日, warehouse_id=通路帳號的預設倉, carrier=fulfillment.carrier,
    tracking_no=fulfillment.tracking_number)`；沒有預設倉時沿用銷售訂單的出貨倉；
  - `return_requested` → `return_requested`（使用者到子專案 2 開銷貨退回單）。

子專案 2 的呼叫一律包在 SAVEPOINT 內：`amount_mismatch` → `amount_mismatch`（`params` 是
`detail`）、`stock_insufficient` → `stock_insufficient`（`params` 是 `detail`，含倉庫名稱）、
`already_shipped` → `cancelled_after_shipped`；攔下時先回滾 SAVEPOINT（子專案 2 的半套寫入不
留下），其他錯誤照常拋出（整個命令回滾）。
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from src.core.problem import Problem
from src.modules.channels.entity import ChannelOrderRow
from src.modules.channels.unified import UnifiedOrder
from src.modules.einvoice import api as einvoice_api
from src.modules.erp.sales import api as sales_api
from src.modules.erp.sales.channel_entity import ChannelAccountRow
from src.modules.erp.sales.orders import BUYER_KEYS, OPEN, TEXT_MAX
from src.platform.context import CommandContext
from src.platform.events import TAIPEI

CANCEL_REASON = "平台訂單已取消"
VOIDED = "voided"
# 平台狀態：貨已經離開倉庫
SHIPPED_LIKE = frozenset({"shipped", "delivered", "completed"})
# 第一次到這些狀態時建立銷售訂單
CREATE_ON = frozenset({"awaiting_shipment"}) | SHIPPED_LIKE
# 子專案 2 的錯誤碼 → 待處理代碼（只有這幾種轉成待處理，其他照常拋出）
ATTENTION_OF_PROBLEM: dict[str, str] = {
    "amount_mismatch": "amount_mismatch",
    "stock_insufficient": "stock_insufficient",
    "already_shipped": "cancelled_after_shipped",
}


@dataclass
class SyncResult:
    attention: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    # 這次建立的銷售訂單（`channel_order.accepted` 用）
    accepted: sales_api.ChannelOrderResult | None = None
    shipment_id: uuid.UUID | None = None


def _text(value: str | None) -> str | None:
    """買方快照的欄位：去除前後空白，超過子專案 2 的長度上限時截斷
    （不讓個資欄位的長度擋下訂單）。"""
    if value is None:
        return None
    text = value.strip()
    return text[:TEXT_MAX] if text else None


def _address(order: UnifiedOrder) -> str | None:
    recipient = order.recipient
    if recipient.address:
        return recipient.address
    if recipient.cvs is not None:
        return f"{recipient.cvs.brand} {recipient.cvs.store_name or recipient.cvs.store_id}"
    return None


def _buyer(order: UnifiedOrder) -> dict[str, str | None]:
    """`{name, phone, email, address}`：姓名與電話以買方為主、沒有時用收件人；地址是收件地址或
    「{超商品牌} {門市名稱}」。"""
    values = {
        "name": order.buyer.name or order.recipient.name,
        "phone": order.buyer.phone or order.recipient.phone,
        "email": order.buyer.email,
        "address": _address(order),
    }
    return {key: _text(values[key]) for key in BUYER_KEYS}


def _payment_status(order: UnifiedOrder) -> str:
    """取貨付款 → `cod`；有付款時間 → `paid`；其他 `unpaid`。"""
    if order.fulfillment.cod_amount:
        return "cod"
    return "paid" if order.paid_at is not None else "unpaid"


def to_channel_order(
    order: UnifiedOrder, invoice_by: str, account: ChannelAccountRow
) -> sales_api.ChannelOrder:
    """統一訂單 → 子專案 2 的 `ChannelOrder`（細部設計 §5.8 的欄位對應）。"""
    hint = order.invoice_hint
    return sales_api.ChannelOrder(
        channel_account_id=account.id,
        channel_order_no=order.source.external_order_id,
        placed_at=order.placed_at,
        lines=[
            sales_api.ChannelOrderLine(
                qty=line.quantity,
                unit_price_minor=line.unit_price_cents,
                item_code=line.seller_sku,
                line_discount=line.line_discount,
            )
            for line in order.lines
        ],
        order_total=order.amounts.order_total,
        buyer=_buyer(order),
        invoice_by=invoice_by,
        buyer_tax_id=hint.buyer_tax_id if hint is not None else None,
        carrier_type=hint.carrier_type if hint is not None else None,
        carrier_id=hint.carrier_id if hint is not None else None,
        npoban=hint.npoban if hint is not None else None,
        payment_status=_payment_status(order),
        paid_at=order.paid_at,
        payment_note=None,
        order_discount=order.amounts.seller_discount,
        platform_discount=order.amounts.platform_discount,
        shipping_fee=order.amounts.shipping_fee_buyer,
        warehouse_id=account.default_warehouse_id,
    )


def _guarded[T](ctx: CommandContext, fn: Callable[[], T]) -> tuple[T | None, Problem | None]:
    """在 SAVEPOINT 內呼叫子專案 2；`ATTENTION_OF_PROBLEM` 的錯誤回滾 SAVEPOINT 後回傳，
    其他錯誤回滾後照常拋出。"""
    ctx.db.flush()
    savepoint = ctx.db.begin_nested()
    try:
        out = fn()
        ctx.db.flush()
    except Problem as exc:
        savepoint.rollback()
        if exc.code not in ATTENTION_OF_PROBLEM:
            raise
        return None, exc
    except BaseException:
        savepoint.rollback()
        raise
    savepoint.commit()
    return out, None


def _attention(problem: Problem) -> SyncResult:
    detail = dict(problem.detail) if isinstance(problem.detail, dict) else {}
    code = ATTENTION_OF_PROBLEM[problem.code]
    return SyncResult(code, detail if code != "cancelled_after_shipped" else {})


def _missing(order: UnifiedOrder, missing: list[dict[str, Any]]) -> SyncResult:
    first = missing[0]
    n = int(first.get("line_no", 1))
    line = order.lines[n - 1] if 0 < n <= len(order.lines) else order.lines[0]
    return SyncResult(
        "sku_unknown", {"line_no": n, "sku": line.seller_sku or first.get("key"), "name": line.name}
    )


def _create(
    ctx: CommandContext, row: ChannelOrderRow, order: UnifiedOrder, account: ChannelAccountRow
) -> SyncResult:
    """建立銷售訂單；成功時 `row` 記下銷售訂單（`accepted` 是這次新建的結果），否則回傳待處理。"""
    invoice_by = einvoice_api.responsibility(ctx, account.id, order.placed_at)
    payload = to_channel_order(order, invoice_by, account)
    result, problem = _guarded(
        ctx, lambda: sales_api.create_channel_order(ctx, payload, confirm=True)
    )
    if problem is not None:
        return _attention(problem)
    assert result is not None
    if result.missing or result.order_id is None:
        return _missing(order, result.missing)
    row.sales_order_id = result.order_id
    row.accepted_money_digest = row.money_digest
    ctx.db.add(row)
    return SyncResult(accepted=result if result.created else None)


def _ship(
    ctx: CommandContext, row: ChannelOrderRow, order: UnifiedOrder, account: ChannelAccountRow
) -> SyncResult:
    """銷售訂單還有沒出的數量時，以通路帳號的預設倉全部出貨。"""
    assert row.sales_order_id is not None
    view = sales_api.order_view(ctx.db, ctx.require_workspace().id, row.sales_order_id)
    if view is None or view.status not in OPEN:
        return SyncResult()
    order_id = row.sales_order_id
    shipment_id, problem = _guarded(
        ctx,
        lambda: sales_api.ship_order(
            ctx,
            order_id,
            doc_date=ctx.now.astimezone(TAIPEI).date(),
            warehouse_id=account.default_warehouse_id,
            carrier=order.fulfillment.carrier,
            tracking_no=order.fulfillment.tracking_number,
        ),
    )
    if problem is not None:
        return _attention(problem)
    return SyncResult(shipment_id=shipment_id)


def _cancel(ctx: CommandContext, row: ChannelOrderRow, account: ChannelAccountRow) -> SyncResult:
    assert row.sales_order_id is not None
    view = sales_api.order_view(ctx.db, ctx.require_workspace().id, row.sales_order_id)
    if view is None or view.status == VOIDED:
        return SyncResult()
    _, problem = _guarded(
        ctx,
        lambda: sales_api.cancel_channel_order(
            ctx, account.id, row.external_order_id, reason=CANCEL_REASON
        ),
    )
    return _attention(problem) if problem is not None else SyncResult()


def apply(
    ctx: CommandContext, row: ChannelOrderRow, order: UnifiedOrder, account: ChannelAccountRow
) -> SyncResult:
    """依平台狀態同步子專案 2（規則見模組說明）；回傳待處理與這次建立的銷售訂單。"""
    status = order.status
    if status == "unknown":
        return SyncResult("unknown_status", {"status_raw": order.status_raw})
    if row.sales_order_id is None:
        if status == "return_requested":
            return SyncResult("return_requested")
        if status not in CREATE_ON:
            return SyncResult()
        created = _create(ctx, row, order, account)
        if row.sales_order_id is None or status not in SHIPPED_LIKE:
            return created
        shipped = _ship(ctx, row, order, account)
        shipped.accepted = created.accepted
        return shipped
    if status == "cancelled":
        return _cancel(ctx, row, account)
    if row.money_digest != row.accepted_money_digest:
        return SyncResult("amount_changed_after_accept")
    if status in SHIPPED_LIKE:
        return _ship(ctx, row, order, account)
    if status == "return_requested":
        return SyncResult("return_requested")
    return SyncResult()
