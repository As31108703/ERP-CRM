"""給其他子專案呼叫的銷售介面（藍圖 #50、#51、#56、#57、#59；子專案 2 §5.13）。

都在呼叫方的命令交易內執行（帳號或系統身分都可以），本身不檢查角色權限。

- `create_order(ctx, *, customer_id, doc_date, lines, price_includes_tax, confirm=True,
  buyer=None)`：建立（並確認）一般訂單，回傳訂單 id；與 HTTP `POST /sales/sales-orders` 走同一套
  邏輯（`orders.create`、`orders.confirm_doc`）。`lines` 的形狀同 HTTP 明細
  （`{item_id, qty, unit_price_minor?, ...}`），`buyer` 同 HTTP 的買方快照
  （`{name, phone, email, address}`，發票請求的 `buyer_email` 取自這裡）。子專案 6 的訂閱費以系統
  身分呼叫（買方 email 是客戶公司的老闆，B2B 發票以 email 寄送）；
- `validate_invoice_fields(*, buyer_tax_id, carrier_type, carrier_id, npoban)`：買方發票資訊的
  檢查，規則與錯誤和訂單表頭相同（不合法時拋出同一個 Problem）；子專案 5 建立通路訂單前預先檢查；
- `create_channel_order(ctx, order, confirm=True) -> ChannelOrderResult`、
  `cancel_channel_order(ctx, channel_account_id, channel_order_no, reason) -> uuid.UUID`：
  見 `channel_orders`。

出貨與發票（藍圖 #52、#53、#34；Task 11）：
- `ship_order(ctx, order_id, doc_date, warehouse_id=None, lines=None, carrier=None,
  tracking_no=None) -> uuid.UUID`：由訂單建立並過帳出貨單（與 HTTP 同一套邏輯）；`lines=None`
  表示剩下的數量全部出貨（給了 `warehouse_id` 時每一列都從這個倉庫出）；`lines` 的形狀同 HTTP
  出貨明細（`{source_line_id, item_id, qty, warehouse_id?, lot_no?}`）；批號依先到期先出；
  庫存不足 409 `stock_insufficient`（通路訂單不例外）；
- `post_shipment(ctx, shipment_id)`：草稿出貨單過帳（與命令 `shipment.post`「確認出貨」同一套
  邏輯，`shipments.post_doc`）；子專案 5 刷到草稿出貨單時先過帳再帶回託運單號；
- `set_tracking(ctx, shipment_id, carrier, tracking_no)`：同命令 `shipment.set_tracking`，
  已過帳的出貨單寫 `sales.tracking_set`；
- `reverse_shipment(ctx, shipment_id, reason, doc_date) -> "voided" | "returned" | "none"`：沖回
  一張已過帳的出貨單（子專案 6 Task 10：停止訂閱時作廢訂閱費帳單）。還沒開發票、也沒有退回時
  作廢出貨單（撤回發票請求，與命令 `shipment.void` 同一套邏輯）並作廢訂單；已開發票或已有退回時
  以剩下的數量開銷貨退回單並過帳（`sales_return.create`／`post` 同一套邏輯），發票依子專案 4 的
  一般流程作廢或開折讓。已作廢或已全部退回時回 `"none"`。發票正在開立時 409
  `invoice_in_progress`（稍後再試）；
- `invoice_issued`／`invoice_voided`／`invoice_adjusted`：發票請求的回呼（見 `callbacks`）；
  子專案 4 以系統身分執行同名命令（`sales.invoice_*`，handler 為 `callbacks` 的同名函式）；
- `open_demand(db, company_id, *, item_ids=None) -> list[OpenDemand]`：已確認與部分出貨訂單
  尚未出貨的庫存數量（組合商品展開成單品，日期是交期），見 `demand`；已承諾量與物料需求規劃共用；
- 唯讀查詢（不需要命令 context，找不到或屬於別家公司時回 None／空清單）：
  `order_view(db, company_id, order_id) -> OrderView | None`（訂單表頭、明細與出貨／物流摘要，
  子專案 5 用）、`shipment_invoice_nos(db, company_id, shipment_ids) -> {id: 發票號碼 | None}`
  （子專案 3 用）、`deposit_applied_total(db, company_id, request_id) -> int`（訂金已被扣抵的
  含稅分，子專案 4 用）。
"""

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from sqlalchemy import func, select
from sqlmodel import Session

from src.core.problem import Problem
from src.modules.erp.common import docs
from src.modules.erp.common.qty import format_qty
from src.modules.erp.sales import callbacks, channel_orders, orders, returns, shipments
from src.modules.erp.sales.channel_orders import ChannelOrder, ChannelOrderLine, ChannelOrderResult
from src.modules.erp.sales.demand import OpenDemand, open_demand
from src.modules.erp.sales.entity import SalesOrderLineRow, SalesOrderRow
from src.modules.erp.sales.orders import validate_invoice_fields
from src.modules.erp.sales.shipment_entity import ReturnRow, ShipmentDepositRow, ShipmentRow
from src.platform.context import CommandContext

__all__ = [
    "ChannelOrder",
    "ChannelOrderLine",
    "ChannelOrderResult",
    "OpenDemand",
    "OrderLineView",
    "OrderView",
    "ShipmentView",
    "cancel_channel_order",
    "create_channel_order",
    "create_order",
    "deposit_applied_total",
    "invoice_adjusted",
    "invoice_issued",
    "invoice_voided",
    "open_demand",
    "order_view",
    "post_shipment",
    "reverse_shipment",
    "set_tracking",
    "ship_order",
    "shipment_invoice_nos",
    "validate_invoice_fields",
]


def _plain(value: Any) -> Any:
    return str(value) if isinstance(value, uuid.UUID) else value


def create_order(
    ctx: CommandContext,
    *,
    customer_id: uuid.UUID,
    doc_date: date,
    lines: list[dict[str, Any]],
    price_includes_tax: bool,
    confirm: bool = True,
    buyer: dict[str, str | None] | None = None,
) -> uuid.UUID:
    body: dict[str, Any] = {
        "customer_id": str(customer_id),
        "doc_date": doc_date.isoformat(),
        "price_includes_tax": price_includes_tax,
        "lines": [{k: _plain(v) for k, v in line.items()} for line in lines],
    }
    if buyer is not None:
        body["buyer"] = buyer
    order_id = orders.create(ctx, body)
    if confirm:
        orders.confirm_doc(ctx, docs.load(ctx, SalesOrderRow, order_id))
    return uuid.UUID(order_id)


def create_channel_order(
    ctx: CommandContext, order: ChannelOrder, confirm: bool = True
) -> ChannelOrderResult:
    return channel_orders.create(ctx, order, confirm)


def cancel_channel_order(
    ctx: CommandContext, channel_account_id: uuid.UUID, channel_order_no: str, reason: str
) -> uuid.UUID:
    return channel_orders.cancel(ctx, channel_account_id, channel_order_no, reason)


# --- 出貨與發票（Task 11）------------------------------------------------------------------


def ship_order(
    ctx: CommandContext,
    order_id: uuid.UUID,
    doc_date: date,
    warehouse_id: uuid.UUID | None = None,
    lines: list[dict[str, Any]] | None = None,
    carrier: str | None = None,
    tracking_no: str | None = None,
) -> uuid.UUID:
    body: dict[str, Any] = {
        "source_kind": orders.KIND,
        "source_id": str(order_id),
        "doc_date": doc_date.isoformat(),
    }
    if warehouse_id is not None:
        body["warehouse_id"] = str(warehouse_id)
    if lines is None and warehouse_id is not None:
        order = docs.load(ctx, SalesOrderRow, order_id)
        lines = [
            {**line, "warehouse_id": str(warehouse_id)} for line in shipments.prefill(ctx, order)
        ]
    if lines is not None:
        body["lines"] = [{k: _plain(v) for k, v in line.items()} for line in lines]
    if carrier is not None:
        body["carrier"] = carrier
    if tracking_no is not None:
        body["tracking_no"] = tracking_no
    shipment_id = shipments.create(ctx, body)
    shipments.post_doc(ctx, docs.load(ctx, ShipmentRow, shipment_id))
    return uuid.UUID(shipment_id)


def post_shipment(ctx: CommandContext, shipment_id: uuid.UUID) -> None:
    shipments.post_doc(ctx, docs.load(ctx, ShipmentRow, shipment_id))


def reverse_shipment(
    ctx: CommandContext, shipment_id: uuid.UUID, reason: str, doc_date: date
) -> Literal["voided", "returned", "none"]:
    doc = docs.load(ctx, ShipmentRow, shipment_id)
    if doc.status != docs.POSTED:
        return "none"
    if not doc.invoice_no and not shipments.has_returns(ctx, doc):
        shipments.void(ctx, {"reason": reason}, str(doc.id), doc.row_version)
        order = shipments.order_of(ctx, doc)
        if order is not None and order.status in orders.VOIDABLE:
            orders.void_doc(ctx, order, reason, channel=False)
        return "voided"
    body = {"shipment_id": str(doc.id), "doc_date": doc_date.isoformat(), "notes": reason}
    try:
        return_id = returns.create(ctx, body)
    except Problem as exc:
        if exc.code == "nothing_to_return":
            return "none"
        raise
    returns.post(ctx, {}, return_id, docs.load(ctx, ReturnRow, return_id).row_version)
    return "returned"


def set_tracking(
    ctx: CommandContext, shipment_id: uuid.UUID, carrier: str, tracking_no: str
) -> None:
    shipments.apply_tracking(ctx, docs.load(ctx, ShipmentRow, shipment_id), carrier, tracking_no)


def invoice_issued(
    ctx: CommandContext, request_id: int, invoice_no: str, invoice_date: date
) -> None:
    callbacks.issued(ctx, request_id, invoice_no, invoice_date)


def invoice_voided(ctx: CommandContext, request_id: int, invoice_no: str) -> None:
    callbacks.voided(ctx, request_id, invoice_no)


def invoice_adjusted(
    ctx: CommandContext,
    request_id: int,
    result: Literal["voided", "allowance"],
    number: str,
    date: date,
) -> None:
    callbacks.adjusted(ctx, request_id, result, number, date)


@dataclass(frozen=True)
class OrderLineView:
    id: uuid.UUID
    line_kind: str
    item_id: uuid.UUID | None
    description: str | None
    qty: str
    shipped_qty: str


@dataclass(frozen=True)
class ShipmentView:
    id: uuid.UUID
    doc_no: str
    doc_date: date
    status: str
    carrier: str | None
    tracking_no: str | None
    invoice_no: str | None
    invoice_date: date | None


@dataclass(frozen=True)
class OrderView:
    id: uuid.UUID
    doc_no: str
    doc_date: date
    status: str
    status_label: str
    customer_id: uuid.UUID | None
    channel_account_id: uuid.UUID | None
    channel_order_no: str | None
    lines: list[OrderLineView]
    shipments: list[ShipmentView]


def order_view(db: Session, company_id: uuid.UUID, order_id: uuid.UUID) -> OrderView | None:
    """訂單表頭、明細與出貨（含物流單號、發票號碼）摘要；出貨依建立順序，含已作廢的。"""
    order = db.get(SalesOrderRow, {"workspace_id": company_id, "id": order_id})
    if order is None:
        return None
    lines = db.execute(
        select(SalesOrderLineRow)
        .where(SalesOrderLineRow.workspace_id == company_id, SalesOrderLineRow.doc_id == order_id)
        .order_by(SalesOrderLineRow.line_no)  # type: ignore[arg-type]
    ).scalars()
    ships = db.execute(
        select(ShipmentRow)
        .where(ShipmentRow.workspace_id == company_id, ShipmentRow.order_id == order_id)
        .order_by(ShipmentRow.seq)  # type: ignore[arg-type]
    ).scalars()
    return OrderView(
        id=order.id,
        doc_no=order.doc_no,
        doc_date=order.doc_date,
        status=order.status,
        status_label=docs.status_label(order),
        customer_id=order.customer_id,
        channel_account_id=order.channel_account_id,
        channel_order_no=order.channel_order_no,
        lines=[
            OrderLineView(
                id=r.id,
                line_kind=r.line_kind,
                item_id=r.item_id,
                description=r.description,
                qty=format_qty(r.qty),
                shipped_qty=format_qty(r.shipped_qty),
            )
            for r in lines
        ],
        shipments=[
            ShipmentView(
                id=s.id,
                doc_no=s.doc_no,
                doc_date=s.doc_date,
                status=s.status,
                carrier=s.carrier,
                tracking_no=s.tracking_no,
                invoice_no=s.invoice_no,
                invoice_date=s.invoice_date,
            )
            for s in ships
        ],
    )


def shipment_invoice_nos(
    db: Session, company_id: uuid.UUID, shipment_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str | None]:
    """出貨單目前的發票號碼（還沒開立為 None）；找不到或屬於別家公司的 id 不在結果中。"""
    if not shipment_ids:
        return {}
    rows = db.execute(
        select(ShipmentRow.id, ShipmentRow.invoice_no).where(
            ShipmentRow.workspace_id == company_id,
            ShipmentRow.id.in_(shipment_ids),  # type: ignore[attr-defined]
        )
    ).all()
    return {sid: number for sid, number in rows}


def deposit_applied_total(db: Session, company_id: uuid.UUID, request_id: int) -> int:
    """訂金請求目前被出貨扣抵的含稅金額（分）：未沖回的扣抵紀錄（出貨單作廢時沖回）合計；
    銷貨退回按比例沖回的部分不扣除（子專案 4 以它擋下「已扣抵的訂金發票」作廢）。"""
    total = db.execute(
        select(func.coalesce(func.sum(ShipmentDepositRow.net + ShipmentDepositRow.tax), 0)).where(
            ShipmentDepositRow.workspace_id == company_id,
            ShipmentDepositRow.request_id == request_id,
            ShipmentDepositRow.reversed.is_(False),  # type: ignore[attr-defined]
        )
    ).scalar_one()
    return int(total) * 100
