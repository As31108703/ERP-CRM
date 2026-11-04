"""銷售單據的 HTTP（子專案 2 §5.8），只在正式模式掛上（模組 `sales`）。

單據（`routes.mount`，形狀見 `common.routes`，寫入需 `sales:write`、讀取需 `sales:read`）：
- 報價單 `/api/v1/sales/quotes`（`sales_quote.*`）：動作 `send`、`accept`、`decline`、`revise`、
  `to_order`、`void`（`revise`、`to_order` 的結果是新單據的 id）
- 訂單 `/api/v1/sales/sales-orders`（`sales_order.*`；模擬版占用 `/api/v1/sales/orders`）：
  動作 `confirm`、`close`、`void`、`set_deposit`、`create_customer`
"""

from typing import Any

from fastapi import APIRouter

from src.modules.erp.common import routes
from src.modules.erp.sales import orders, quotes
from src.modules.erp.sales.entity import QuoteRow, SalesOrderRow
from src.platform import commands
from src.platform.commands import Command

MODULE = "sales"
QUOTE = quotes.PREFIX
ORDER = orders.PREFIX

commands.register_production(
    MODULE,
    Command(f"{QUOTE}.create", "sales:write", "create", label="新增報價單"),
    Command(f"{QUOTE}.update", "sales:write", "update", label="修改報價單"),
    Command(f"{QUOTE}.send", "sales:write", "transition", label="送出報價單"),
    Command(f"{QUOTE}.accept", "sales:write", "transition", label="客戶接受報價"),
    Command(f"{QUOTE}.decline", "sales:write", "transition", label="客戶拒絕報價"),
    Command(f"{QUOTE}.revise", "sales:write", "create", label="報價另存新版"),
    Command(f"{QUOTE}.void", "sales:write", "transition", label="作廢報價單"),
    Command(f"{QUOTE}.to_order", "sales:write", "create", label="報價轉訂單"),
    Command(f"{ORDER}.create", "sales:write", "create", label="新增訂單"),
    Command(f"{ORDER}.update", "sales:write", "update", label="修改訂單"),
    Command(f"{ORDER}.confirm", "sales:write", "transition", label="確認訂單"),
    Command(f"{ORDER}.close", "sales:write", "transition", label="結案訂單"),
    Command(f"{ORDER}.void", "sales:write", "transition", label="作廢訂單"),
    Command(f"{ORDER}.set_deposit", "sales:write", "update", label="登記訂金"),
    Command(f"{ORDER}.create_customer", "sales:write", "create", label="訂單買方建立為客戶"),
)

router = APIRouter(prefix="/api/v1/sales")


def _mount(base: str, prefix: str, model: type[Any], mod: Any, verbs: tuple[str, ...]) -> None:
    routes.mount(
        router,
        routes.DocResource(
            base=base,
            action_prefix=prefix,
            module=MODULE,
            read_permission="sales:read",
            model=model,
            create=mod.create,
            update=mod.update,
            verbs={verb: (f"{prefix}.{verb}", getattr(mod, verb)) for verb in verbs},
            out=mod.out,
            summary=mod.summary,
        ),
    )


_mount(
    "/quotes", QUOTE, QuoteRow, quotes, ("send", "accept", "decline", "revise", "to_order", "void")
)
_mount(
    "/sales-orders",
    ORDER,
    SalesOrderRow,
    orders,
    ("confirm", "close", "void", "set_deposit", "create_customer"),
)
