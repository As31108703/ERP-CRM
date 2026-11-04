"""給其他子專案呼叫的銷售介面（藍圖 #50、#51、#56、#57、#59；子專案 2 §5.13）。

都在呼叫方的命令交易內執行（帳號或系統身分都可以），本身不檢查角色權限。

- `create_order(ctx, *, customer_id, doc_date, lines, price_includes_tax, confirm=True)`：
  建立（並確認）一般訂單，回傳訂單 id；與 HTTP `POST /sales/sales-orders` 走同一套邏輯
  （`orders.create`、`orders.confirm_doc`）。`lines` 的形狀同 HTTP 明細
  （`{item_id, qty, unit_price_minor?, ...}`）。子專案 6 的訂閱費以系統身分呼叫；
- `create_channel_order(ctx, order, confirm=True) -> ChannelOrderResult`、
  `cancel_channel_order(ctx, channel_account_id, channel_order_no, reason) -> uuid.UUID`：
  見 `channel_orders`。
"""

import uuid
from datetime import date
from typing import Any

from src.modules.erp.common import docs
from src.modules.erp.sales import channel_orders, orders
from src.modules.erp.sales.channel_orders import ChannelOrder, ChannelOrderLine, ChannelOrderResult
from src.modules.erp.sales.entity import SalesOrderRow
from src.platform.context import CommandContext

__all__ = [
    "ChannelOrder",
    "ChannelOrderLine",
    "ChannelOrderResult",
    "cancel_channel_order",
    "create_channel_order",
    "create_order",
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
) -> uuid.UUID:
    body = {
        "customer_id": str(customer_id),
        "doc_date": doc_date.isoformat(),
        "price_includes_tax": price_includes_tax,
        "lines": [{k: _plain(v) for k, v in line.items()} for line in lines],
    }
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
